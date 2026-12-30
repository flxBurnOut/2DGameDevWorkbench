"""Measurements on the native stage and a separate, conservative SAM repair copy."""
from __future__ import annotations

from bisect import bisect_left
from collections import deque
from collections.abc import Collection, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from io import BytesIO
from itertools import groupby
from math import ceil, dist, inf, isfinite
from pathlib import Path
from statistics import median
from typing import Literal

from PIL import Image, ImageChops, ImageFilter, ImageOps
from pydantic import Field, model_serializer

from .contracts import Contract, Count, FileRef, Size
from .frame_ops import exterior_mask, visible_rgba_equal
from .sam_bridge import VisibleLayers
from .stage_ops import XY, part_mask, visible_mask

RGB = tuple[int, int, int]
Point = tuple[float, float]


def _nonnegative(*values: float) -> None:
    if any(not isfinite(v) or v < 0 for v in values):
        raise ValueError("expected finite nonnegative pixel, ratio or RGB tolerances")


def _binary(mask: Image.Image, size: XY) -> Image.Image:
    return part_mask(mask, Image.new("L", size, 255))


def _points(mask: Image.Image):
    bounds = mask.getbbox()
    if bounds:
        l, t, r, b = bounds
        pixels = mask.load()
        for y in range(t, b):
            for x in range(l, r):
                if pixels[x, y]:
                    yield x, y


def components(mask: Image.Image, *, max_gap: int = 0) -> list[set[XY]]:
    """Eight-neighbour components. Optional gaps link observations without adding any pixels."""
    if type(max_gap) is not int or max_gap < 0:
        raise ValueError("invalid pixel gap for component association")
    radius = min(1 + max_gap,max(mask.size))
    remaining = set(_points(_binary(mask, mask.size)))
    groups = []
    while remaining:
        point = remaining.pop()
        group, todo = {point}, [point]
        while todo:
            x, y = todo.pop()
            for nx in range(max(0,x-radius), min(mask.width,x+radius+1)):
                for ny in range(max(0,y-radius), min(mask.height,y+radius+1)):
                    if (nx, ny) in remaining:
                        remaining.remove((nx, ny))
                        group.add((nx, ny))
                        todo.append((nx, ny))
        groups.append(group)
    return sorted(groups, key=lambda g: (-len(g), min(g)))


def palette(image: Image.Image, mask: Image.Image | None = None) -> set[RGB]:
    rgba = image.convert("RGBA")
    if mask is not None:
        rgba = Image.composite(rgba, Image.new("RGBA", rgba.size), part_mask(mask, visible_mask(rgba)))
    return {color[:3] for _, color in rgba.getcolors(rgba.width * rgba.height) if color[3]}


def _nearest_color(rgb: RGB, colors: Collection[RGB]) -> float:
    return min((dist(rgb, color) for color in colors), default=inf)


def color_mask(image: Image.Image, region: Image.Image, colors: Collection[RGB], tolerance: float,
               *, competitors: Collection[RGB] = ()) -> Image.Image:
    """Match only visible pixels inside a supplied search region, in RGB distance units."""
    _nonnegative(tolerance)
    rgba = image.convert("RGBA")
    search = ImageChops.darker(_binary(region, image.size), visible_mask(rgba))
    mask = Image.new("L", rgba.size)
    px, dst, cache = rgba.load(), mask.load(), {}
    # Each swatch has its own separation radius; a low-contrast shadow must
    # not shrink the admissible radius of a distinctive highlight.
    radii = {c:min(tolerance,_nearest_color(c,competitors)/2) for c in colors if c not in competitors}
    for xy in _points(search):
        rgb = px[xy][:3]
        if rgb not in cache:
            cache[rgb] = any(dist(rgb,c) <= radius for c,radius in radii.items())
        if cache[rgb]:
            dst[xy] = 255
    return mask


@dataclass(frozen=True)
class GateResult:
    codes: tuple[str, ...]
    measurements: dict

    @property
    def passed(self) -> bool:
        return not self.codes


def _pair(reference: Image.Image, observed: Image.Image):
    a, b = (_binary(mask, reference.size) for mask in (reference, observed))
    if not a.getbbox():
        raise ValueError("reference witness has no visible pixels")
    return a, b


def check_contact(effector: Image.Image | None, target: Image.Image | None, *, max_distance_px: float) -> GateResult:
    """Minimum Euclidean distance between visible part pixel centres on the same native grid."""
    _nonnegative(max_distance_px)
    size = next((m.size for m in (effector, target) if m is not None), None)
    masks = [_binary(m, size) if m is not None else None for m in (effector, target)]
    missing = [name for name, m in zip(("effector", "target"), masks) if m is None or not m.getbbox()]
    data = {"max_distance_px": max_distance_px, "distance_px": None, "closest_pair": None,
            "unobserved": missing}
    if missing:
        return GateResult(("CONTACT_UNOBSERVABLE",), data)
    a, b = masks
    overlap = ImageChops.darker(a, b)
    if overlap.getbbox():
        xy = next(_points(overlap))
        pair = (xy, xy)
    else:
        # _points yields rows in increasing x order. Only the two neighbours of x
        # in each target row can minimize the distance; no image-size-squared matrix.
        rows = [(y, [p[0] for p in points]) for y, points in groupby(_points(b), key=lambda p: p[1])]
        best_sq = inf
        for x, y in _points(a):
            for ty, xs in rows:
                dy_sq = (ty-y)**2
                if dy_sq >= best_sq:
                    continue
                i = bisect_left(xs, x)
                for tx in xs[max(0, i-1):i+1]:
                    sq = dy_sq + (tx-x)**2
                    if sq < best_sq:
                        best_sq, pair = sq, ((x, y), (tx, ty))
    distance = dist(*pair)
    data.update(distance_px=distance, closest_pair=pair)
    return GateResult(("CONTACT_TOO_FAR",) if distance > max_distance_px else (), data)


def _supports(mask: Image.Image, depth: int) -> list[Point]:
    """Independent bottom edge and median sole x for each occupied run in the support band."""
    if type(depth) is not int or depth < 1:
        raise ValueError("support band depth must be a positive integer")
    bbox = mask.getbbox()
    if not bbox:
        return []
    l, t, r, b = bbox
    top = max(t, b-depth)
    px = mask.load()
    columns = [x for x in range(l, r) if any(px[x,y] for y in range(top,b))]
    soles = []
    for _, group in groupby(enumerate(columns), lambda ix: ix[1]-ix[0]):
        xs = [x for _, x in group]
        y = next(y for y in range(b-1, top-1, -1) if any(px[x,y] for x in xs))
        soles.append((median(x for x in xs if px[x,y]), y+1))
    return soles


def check_subject(reference: Image.Image, observed: Image.Image, *, support_depth: int,
                  bands: Mapping[str, Image.Image], area_ratios: Point) -> GateResult:
    """Test support count and area in caller-defined bands as subject conservation witnesses."""
    a, b = _pair(reference, observed)
    lo, hi = area_ratios
    _nonnegative(lo, hi)
    if not lo <= 1 <= hi or not bands:
        raise ValueError("supply area witnesses and ratio bounds bracketing one")
    prior, actual = _supports(a,support_depth), _supports(b,support_depth)
    codes = []
    if len(actual) != len(prior):
        codes.append("SUBJECT_EXTRA_SUPPORT" if len(actual) > len(prior) else "SUBJECT_MISSING_SUPPORT")
    areas = {}
    for name, band in bands.items():
        region = _binary(band, a.size)
        old, new = (ImageChops.darker(mask,region).histogram()[255] for mask in (a,b))
        if not old:
            raise ValueError("reference area band is empty")
        areas[name] = {"reference": old, "observed": new, "ratio": new/old}
    if any(not lo <= v["ratio"] <= hi for v in areas.values()):
        codes.append("SUBJECT_BAND_AREA")
    return GateResult(tuple(codes), {"reference_supports": prior, "observed_supports": actual, "bands": areas})


def check_ground(reference: Image.Image, observed: Image.Image, *, support_depth: int,
                 side: Literal["left","right"], tolerance: Point, expected_delta: Point = (0,0),
                 require_same_count: bool = True) -> GateResult:
    a, b = _pair(reference, observed)
    _nonnegative(*tolerance)
    if side not in ("left","right") or not all(map(isfinite,expected_delta)):
        raise ValueError("invalid support or planned displacement")
    idx = 0 if side == "left" else -1
    supports, actual = _supports(a,support_depth), _supports(b,support_depth)
    prior = supports[idx]
    if not actual:
        return GateResult(("GROUND_UNOBSERVED",), {"reference": prior, "observed": None})
    if require_same_count and len(supports) != len(actual):
        return GateResult(("GROUND_IDENTITY_AMBIGUOUS",), {"reference": supports, "observed": actual,
                                                          "residual_xy": None})
    dx, dy = (actual[idx][i]-prior[i]-expected_delta[i] for i in (0,1))
    codes = tuple(code for value,limit,code in zip((dx,dy),tolerance,("FOOT_SLIDE_X","GROUND_DRIFT_Y"))
                  if abs(value) > limit)
    return GateResult(codes, {"reference": prior, "observed": actual[idx], "expected_delta": expected_delta,
                              "support_counts":(len(supports),len(actual)), "residual_xy": (dx,dy)})


def check_motion(reference: Image.Image, observed: Image.Image, *, vector: Point,
                 mode: Literal["expand","translate"], min_progress: Point, tolerance: Point) -> GateResult:
    """Measure both signed edges. A translating slab cannot pass an expansion test."""
    a, b = _pair(reference, observed)
    _nonnegative(*min_progress, *tolerance)
    if mode not in ("expand","translate") or not all(map(isfinite,vector)):
        raise ValueError("invalid signed motion")
    old, new = a.getbbox(), b.getbbox()
    if not new:
        return GateResult(("MOTION_UNOBSERVED",), {"reference_bounds": old, "observed_bounds": None})
    centers = [_centroid(_points(mask)) for mask in (a,b)]
    codes, axes = [], {}
    for i, axis in enumerate("xy"):
        sign = (vector[i] > 0) - (vector[i] < 0)
        lower, upper = new[i]-old[i], new[i+2]-old[i+2]
        center_delta = centers[1][i]-centers[0][i]
        if not sign:
            if min_progress[i]:
                raise ValueError("a stationary axis cannot require forward progress")
            axes[axis] = {"edge_offsets": (lower,upper), "centroid_delta": center_delta}
            if max(abs(lower),abs(upper),abs(center_delta) if mode=="translate" else 0) > tolerance[i]:
                codes.append("MOTION_ORTHOGONAL_DRIFT")
            continue
        near, far = (lower,upper) if sign > 0 else (-upper,-lower)
        center = sign*center_delta
        progress = min(near,far,center) if mode == "translate" else min(far,far-near)
        axes[axis] = {"near": near, "far": far, "size_change": far-near, "progress": progress,
                      "signed_centroid_displacement": center}
        if min(near,far,center) < -tolerance[i]:
            codes.append("MOTION_OPPOSITE")
        if progress + tolerance[i] < min_progress[i]:
            codes.append("MOTION_SHORTFALL")
    return GateResult(tuple(dict.fromkeys(codes)), {"reference_bounds": old, "observed_bounds": new,
                                                    "centroids":centers,"axes": axes})


def _centroid(points: Iterable[XY]) -> Point:
    sx = sy = n = 0
    for x,y in points:
        sx += x
        sy += y
        n += 1
    return sx/n, sy/n


def _associate(targets: list[Point], actual: list[Point], tolerance: Point) -> dict[int,int]:
    """Maximize feasible one-to-one matches before measuring any outliers."""
    neighbours = [sorted((j for j,q in enumerate(actual) if all(abs(p[k]-q[k]) <= tolerance[k] for k in (0,1))),
                         key=lambda j: dist(p,actual[j])) for p in targets]
    owner, paired = {}, {}
    for start in range(len(targets)):
        todo, via = deque([start]), {}
        while todo:
            i = todo.popleft()
            for j in neighbours[i]:
                if j in via:
                    continue
                via[j] = i
                if j in owner:
                    todo.append(owner[j])
                    continue
                # Reverse the augmenting path to keep earlier feasible matches.
                while j is not None:
                    i = via[j]
                    previous = paired.get(i)
                    owner[j], paired[i] = i, j
                    j = previous
                todo.clear()
                break
    pairs = sorted((dist(p,q),i,j) for i,p in enumerate(targets) if i not in paired
                   for j,q in enumerate(actual) if j not in owner)
    for _,i,j in pairs:
        if i not in paired and j not in owner:
            paired[i],owner[j] = j,i
    return paired


def check_feature(reference: Image.Image, feature: Image.Image, observed: Image.Image, *,
                  search: Image.Image, expected_delta: Point, tolerance: Point, rgb_tolerance: float,
                  min_area: int, other_subject: Image.Image | None = None, max_gap: int = 0) -> GateResult:
    """Compare independently detected components with the original part translated by the planned delta."""
    if reference.size != observed.size or type(min_area) is not int or min_area < 1:
        raise ValueError("invalid feature grid or minimum component area")
    _nonnegative(*tolerance, rgb_tolerance)
    if not all(map(isfinite, expected_delta)):
        raise ValueError("invalid feature displacement")
    alpha = visible_mask(reference.convert("RGBA"))
    mask = part_mask(feature,alpha)
    competitors = palette(reference,ImageChops.subtract(alpha,mask))
    if other_subject is not None:
        competitors.update(palette(other_subject))
    colors = palette(reference,mask) - competitors
    prior = [g for g in components(color_mask(reference,mask,colors,0), max_gap=max_gap) if len(g) >= min_area]
    if not prior:
        return GateResult(("FEATURE_UNOBSERVABLE",), {"distinct_colors":len(colors)})
    samples = color_mask(observed,search,colors,rgb_tolerance,competitors=competitors)
    found = [g for g in components(samples, max_gap=max_gap)
             if len(g) >= min_area]
    targets = [(x+expected_delta[0], y+expected_delta[1]) for x,y in map(_centroid,prior)]
    actual = [_centroid(g) for g in found]
    data = {"distinct_colors":len(colors),"expected":targets,"observed":actual,
            "reference_areas":[len(g) for g in prior],"observed_areas":[len(g) for g in found]}
    codes = []
    if len(actual) != len(targets):
        codes.append("FEATURE_COUNT")
    paired = _associate(targets,actual,tolerance)
    for axis, code in enumerate(("FEATURE_X_DRIFT","FEATURE_Y_DRIFT")):
        if any(abs(targets[i][axis]-actual[j][axis]) > tolerance[axis] for i,j in paired.items()):
            codes.append(code)
    data["matches"] = sorted(paired.items())
    return GateResult(tuple(codes),data)


class ContactObservation(Contract):
    """Actual visible parts of the frame being tested; empty or unavailable parts are unknown."""
    effector: FileRef | None = None
    target: FileRef | None = None
    max_distance_px: float = Field(ge=0)


class GateCase(Contract):
    """A replayable frame decision. All masks and reference images are native-stage FileRefs."""
    reference_actor: FileRef
    reference_prop: FileRef
    frame: FileRef
    observed_actor: FileRef
    reference_motion: FileRef
    observed_motion: FileRef
    feature: FileRef
    feature_search: FileRef
    bands: dict[str,FileRef]
    support_depth: Size
    area_ratios: Point
    support_side: Literal["left","right"]
    ground_tolerance: Point
    actor_delta: Point
    vector: Point
    motion_mode: Literal["expand","translate"]
    min_progress: Point
    motion_tolerance: Point
    feature_delta: Point
    feature_tolerance: Point
    rgb_tolerance: float
    min_feature_area: Size
    max_feature_gap: Count = 0
    contact: ContactObservation | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        data = handler(self)
        if self.contact is None:
            data.pop("contact", None)  # preserve archived four-check case fingerprints
        return data

    def evaluate(self, root: Path) -> dict:
        def load(ref):
            with Image.open(BytesIO(ref.read_bytes(root))) as image:
                return image.copy()
        actor, prop, frame = (load(ref).convert("RGBA") for ref in (self.reference_actor,self.reference_prop,self.frame))
        if not actor.size == prop.size == frame.size:
            raise ValueError("gate inputs require a shared native coordinate system")
        a = visible_mask(actor)
        actual = part_mask(load(self.observed_actor),visible_mask(frame))
        checks = {
            "subject":check_subject(a,actual,support_depth=self.support_depth,area_ratios=self.area_ratios,
                                    bands={k:load(ref) for k,ref in self.bands.items()}),
            "ground":check_ground(a,actual,side=self.support_side,support_depth=self.support_depth,
                                  tolerance=self.ground_tolerance,expected_delta=self.actor_delta),
            "motion":check_motion(part_mask(load(self.reference_motion),visible_mask(prop)),
                                  part_mask(load(self.observed_motion),visible_mask(frame)),mode=self.motion_mode,
                                  vector=self.vector,min_progress=self.min_progress,tolerance=self.motion_tolerance),
            "feature":check_feature(prop,load(self.feature),frame,search=load(self.feature_search),
                                    expected_delta=self.feature_delta,tolerance=self.feature_tolerance,
                                    min_area=self.min_feature_area,max_gap=self.max_feature_gap,
                                    rgb_tolerance=self.rgb_tolerance,other_subject=actor),
        }
        if self.contact is not None:
            foreground = visible_mask(frame)
            def observed(ref):
                return part_mask(load(ref), foreground) if ref is not None else None
            checks["contact"] = check_contact(observed(self.contact.effector), observed(self.contact.target),
                                              max_distance_px=self.contact.max_distance_px)
        return {"accepted":all(c.passed for c in checks.values()),"case_sha256":self.fingerprint(),
                "checks":{k:{"passed":c.passed,**asdict(c)} for k,c in checks.items()}}


@dataclass(frozen=True)
class LayerRepair:
    layers: VisibleLayers
    claimed_masks: dict[str, Image.Image]
    applied_to_measured_tracks: Literal[False] = field(default=False, init=False)


def _outer_contour(foreground: Image.Image) -> Image.Image:
    """Visible pixels touching exterior transparency, including the edge of the stage."""
    outside = ImageOps.expand(exterior_mask(ImageOps.invert(foreground)), border=1, fill=255)
    neighbours = outside.filter(ImageFilter.MaxFilter(3)).crop((1,1,foreground.width+1,foreground.height+1))
    return ImageChops.darker(foreground,neighbours)


def clean_unresolved(frame: Image.Image, measured: VisibleLayers, actor_reference: Image.Image,
                     prop_reference: Image.Image, *, isolation_px: float, seam_px: float,
                     rgb_margin: float) -> LayerRepair:
    """Assign from frozen ownership and original palettes in two passes; never propagate new labels."""
    _nonnegative(isolation_px,seam_px,rgb_margin)
    source = frame.convert("RGBA")
    foreground = visible_mask(source)
    unknown = part_mask(measured.unresolved,foreground)
    owners = (measured.actor,measured.prop)
    if any(im.mode != "RGBA" or im.size != frame.size for im in owners):
        raise ValueError("measured layers must share the source RGBA grid")
    masks = tuple(visible_mask(im) for im in owners)
    union = unknown.copy()
    for im,mask in zip(owners,masks):
        original = Image.composite(source,Image.new("RGBA",source.size),mask)
        if not visible_rgba_equal(im,original) or ImageChops.darker(union,mask).getbbox():
            raise ValueError("measured ownership disagrees with original frame pixels")
        union = ImageChops.lighter(union,mask)
    if union.tobytes() != foreground.tobytes():
        raise ValueError("measured ownership does not cover the source")
    palettes = (palette(actor_reference),palette(prop_reference))
    if not all(palettes):
        raise ValueError("both reference palettes must contain visible colors")
    claimed = {f"{step}_{name}":Image.new("L", source.size)
               for step in ("outline","seam") for name in ("actor","prop")}
    # A missing owner provides no distance evidence. Preserve independent
    # repair layers even when there are no eligible claims.
    if not unknown.getbbox() or not all(mask.getbbox() for mask in masks):
        return LayerRepair(VisibleLayers(owners[0].copy(), owners[1].copy(), unknown.copy()), claimed)
    shared = palettes[0] & palettes[1]
    contour = _outer_contour(foreground)
    # Learn which colors actually outline each original sprite. A spatially
    # isolated speck with foreign paint is not evidence of a missing stroke.
    strokes = []
    for i,image in enumerate((actor_reference,prop_reference)):
        edge_colors = palette(image,_outer_contour(visible_mask(image.convert("RGBA"))))
        strokes.append({c:_nearest_color(c,palettes[1-i])/2 for c in edge_colors-shared})
    singletons = {next(iter(g)) for g in components(unknown) if len(g)==1}
    radius = ceil(max(isolation_px,seam_px,2**0.5))
    w,h = frame.size
    distances = {}
    raw = source.load()
    for x,y in _points(unknown):
        rgb = raw[x,y][:3]
        if rgb not in distances:
            distances[rgb] = (*(_nearest_color(rgb,p) for p in palettes),_nearest_color(rgb,shared))
        a,p,shared_distance = distances[rgb]
        if shared_distance == a == p:
            continue
        area = (max(0,x-radius),max(0,y-radius),min(w,x+radius+1),min(h,y+radius+1))
        near = [min((dist((x-area[0],y-area[1]),pt) for pt in _points(mask.crop(area))),default=inf)
                for mask in masks]
        winner = int(near[1] < near[0])
        if ((x,y) in singletons and contour.getpixel((x,y)) and near[winner] <= 2**0.5
                and near[1-winner] > isolation_px and near[winner] < near[1-winner]
                and any(dist(rgb,c) <= limit for c,limit in strokes[winner].items())):
            step = "outline"
        elif max(near) <= seam_px:
            if a == p or abs(a-p) < rgb_margin:
                continue
            winner,step = int(p < a),"seam"
        else:
            continue
        name = ("actor","prop")[winner]
        claimed[f"{step}_{name}"].putpixel((x,y),255)
    remaining = unknown.copy()
    repaired = []
    for name,original in zip(("actor","prop"),owners):
        addition = ImageChops.lighter(claimed[f"outline_{name}"],claimed[f"seam_{name}"])
        repaired.append(Image.composite(source,original,addition))
        remaining = ImageChops.subtract(remaining,addition)
    return LayerRepair(VisibleLayers(*repaired,remaining),claimed)
