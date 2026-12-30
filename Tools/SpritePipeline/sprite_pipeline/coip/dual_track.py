"""Local dual-track extraction on a registered sprite stage. Originals and measured tracks are read-only."""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from io import BytesIO
import json
from math import dist, isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Collection, Literal, Mapping, Sequence

from PIL import Image, ImageChops, ImageFilter, ImageOps
from pixel_prop.quantize import palette_search

from .backends import _blob
from .contracts import FileRef
from .frame_ops import L1Alignment, L1Budget, align_l1, detect_static_changes, restore_static, safe_static_mask
from .gates import clean_unresolved, components, palette
from .pixelize import pixelize_frames
from .sam_bridge import Correction, Prompt, Region, SamBridge, Segmentation, Tracking, VisibleLayers, _binary, restore_hidden_prop, split_visible
from .stage_ops import part_mask, visible_mask
from .vidu_export import write_sprite_files

Size = tuple[int, int]
RGB = tuple[int, int, int]


@dataclass(frozen=True)
class SamplingGrid:
    """The continuous coordinate map is invertible. Resampled RGB and labels are not lossless."""
    native: Size
    working: Size

    def __post_init__(self):
        if (len(self.native)!=2 or len(self.working)!=2 or
                any(type(x) is not int or x < 1 for x in (*self.native, *self.working)) or max(self.working) > 1024):
            raise ValueError("invalid SAM coordinate grid")

    @classmethod
    def fit(cls, size: Size) -> SamplingGrid:
        if len(size)!=2 or any(type(v) is not int or v<=0 for v in size):
            raise ValueError("invalid native canvas")
        ratio = min(1., 1024 / max(size))
        return cls(size, tuple(max(1, round(v * ratio)) for v in size))

    def point(self, xy, *, inverse=False):
        a, b = (self.working, self.native) if inverse else (self.native, self.working)
        return tuple((v + .5) * dst / src - .5 for v, src, dst in zip(xy, a, b, strict=True))

    def native_mask(self, mask: Image.Image) -> Image.Image:
        return _binary(mask, self.working).resize(self.native, Image.Resampling.NEAREST)


def _interior_points(mask, *, erode=True, limit=5):
    box = mask.getbbox()
    if box is None:
        raise ValueError("each reference needs visible material")
    # Prefer interior samples, including on thin parts. Farthest-point sampling in
    # normalized sprite bounds keeps a large torso from taking every point.
    pad = ImageOps.expand(mask, 1)
    depth = pad.filter(ImageFilter.MinFilter(3)).crop((1, 1, mask.width+1, mask.height+1)) if erode else mask
    pool = depth if depth.getbbox() else mask
    xs = [(x, y) for y in range(box[1], box[3]) for x in range(box[0], box[2]) if pool.getpixel((x,y))]
    w, h = box[2]-box[0], box[3]-box[1]
    def distance(p, q):
        return ((p[0]-q[0])/w)**2 + ((p[1]-q[1])/h)**2
    center = ((box[0]+box[2]-1)/2, (box[1]+box[3]-1)/2)
    chosen = [min(xs, key=lambda p: distance(p, center))]
    for _ in range(min(limit, len(xs))-1):
        chosen.append(max(xs, key=lambda p: min(distance(p, q) for q in chosen)))
    return chosen


PromptMode = Literal["whole", "auto-subparts", "registered-parts"]
RegisteredParts = Mapping[str, Mapping[str, Image.Image]]


@dataclass(frozen=True)
class OwnerPart:
    """The reference region is for prompt construction and recall, never a SAM prediction."""
    owner: Literal["actor", "prop"]
    kind: str
    prompt: Prompt
    reference: Image.Image = field(repr=False, compare=False)


def _auto_regions(image, exclusive):
    """Rank thin opening residuals and locally contrasting connected colour regions on the source grid."""
    w, h = exclusive.size
    padded = ImageOps.expand(exclusive, 2)
    opened = padded.filter(ImageFilter.MinFilter(3)).filter(ImageFilter.MaxFilter(3)).crop((2, 2, w+2, h+2))
    thin = components(ImageChops.subtract(exclusive, opened))
    rgb = image.convert("RGB")
    pixels = rgb.load()
    # Build the palette from this owner's visible pixels only. Transparent padding
    # and the opposite owner's materials cannot influence the quantization.
    sites = [(x, y) for y in range(h) for x in range(w) if exclusive.getpixel((x, y))]
    sample = Image.new("RGB", (len(sites), 1))
    sample.putdata([pixels[p] for p in sites])
    indices = sample.quantize(colors=8, dither=Image.Dither.NONE)
    clusters = {}
    for site, index in zip(sites, indices.tobytes(), strict=True):
        if index not in clusters:
            clusters[index] = Image.new("L", exclusive.size)
        clusters[index].putpixel(site, 255)
    contrast = []
    for cluster in clusters.values():
        for region in components(cluster):
            if not 2 <= len(region) <= len(sites) / 2:
                continue
            # Contrast across a real shared edge, not across transparency.
            differences = [dist(pixels[x,y], pixels[nx,ny]) for x,y in sorted(region)
                           for nx,ny in ((x-1,y),(x+1,y),(x,y-1),(x,y+1))
                           if 0 <= nx < w and 0 <= ny < h and exclusive.getpixel((nx,ny)) and (nx,ny) not in region]
            if differences:
                strength = sum(differences) / len(differences)
                if strength >= 48:
                    contrast.append((strength * len(region)**.25, min(region), region))
    contrast.sort(key=lambda row: (-row[0], row[1]))
    chosen = []
    groups = (("thin", (r for r in thin if 2 <= len(r) < len(sites))),
              ("contrast", (row[2] for row in contrast)))
    for kind, candidates in groups:
        accepted = 0
        for region in candidates:
            if any(len(region & prev) >= .75 * min(len(region), len(prev)) for prev in chosen):
                continue
            mask = Image.new("L", exclusive.size)
            for xy in region:
                mask.putpixel(xy, 255)
            accepted += 1
            chosen.append(region)
            yield f"{kind}-{accepted}", kind, mask
            if accepted == 2:
                break


def owner_prompt_parts(actor_start: Image.Image, prop_start: Image.Image, size: Size, *,
                       mode: PromptMode = "whole", registered_parts: RegisteredParts | None = None) -> tuple[OwnerPart, ...]:
    """Project independent first-state originals into the SAM grid. Registered masks use the same sprite stage."""
    if actor_start.size != prop_start.size:
        raise ValueError("registered origins must share the stage")
    if mode not in ("whole", "auto-subparts", "registered-parts") or (registered_parts is not None) != (mode == "registered-parts"):
        raise ValueError("supply registered_parts only in registered-parts mode")
    if registered_parts is not None:
        if (set(registered_parts) - {"actor", "prop"} or
                not all(isinstance(group, Mapping) and all(isinstance(k, str) and k for k in group)
                        for group in registered_parts.values()) or
                not 1 <= sum(map(len, registered_parts.values())) <= 32):
            raise ValueError("expected named actor/prop masks within the 32-part SAM budget")
    grid = SamplingGrid(actor_start.size, size)
    images = (actor_start, prop_start)
    masks = [visible_mask(im.convert("RGBA")) for im in images]
    shared = ImageChops.darker(*masks)
    exclusive = [ImageChops.subtract(mask, shared) for mask in masks]
    sites = [_interior_points(mask) for mask in exclusive]
    parts = []
    for i, name in enumerate(("actor", "prop")):
        regions = [(name, "whole", masks[i])]
        if mode == "registered-parts":
            for key, source in sorted(registered_parts.get(name, {}).items()):
                ref = part_mask(source, masks[i])
                if not ref.getbbox():
                    raise ValueError("registered part needs visible pixels")
                regions.append((f"{name}-{key}", "registered", ref))
            # A whole-material registration (e.g. a single rigid body) should
            # use one SAM ID, not compete against an identical parent object.
            if any(ref.tobytes() == masks[i].tobytes() for _,_,ref in regions[1:]):
                regions.pop(0)
        elif mode == "auto-subparts":
            regions.extend((f"{name}-{key}", kind, ref) for key,kind,ref in _auto_regions(images[i], exclusive[i]))
        for part_id, kind, ref in regions:
            l,t,r,b = ref.getbbox()
            box = (l*size[0]/grid.native[0], t*size[1]/grid.native[1], r*size[0]/grid.native[0], b*size[1]/grid.native[1])
            positive, negative = sites[i], sites[1-i]
            if kind != "whole" and ref.tobytes() != masks[i].tobytes():
                positive = _interior_points(ImageChops.subtract(ref, shared), erode=False)
                # Support a small part against a same-owner surround as well as
                # the other entity. Neither the box nor a point claims a pixel.
                rim = ImageChops.darker(ref.filter(ImageFilter.MaxFilter(5)), ImageChops.subtract(exclusive[i], ref))
                if rim.getbbox():
                    negative = negative + _interior_points(rim, erode=False, limit=3)
            points = tuple(tuple(min(n-1,max(0,v)) for v,n in zip(grid.point(p),size)) for p in positive+negative)
            prompt = Prompt(id=part_id, box=box, points=points, labels=(1,)*len(positive)+(0,)*len(negative))
            prompt.check(size)
            parts.append(OwnerPart(name, kind, prompt, ref))
    if len(parts) > 32:
        raise ValueError("combined parents and registered regions exceed the 32-part SAM budget")
    return tuple(parts)


def owner_prompts(actor_start: Image.Image, prop_start: Image.Image, size: Size, *, mode: PromptMode = "whole",
                  registered_parts: RegisteredParts | None = None) -> tuple[Prompt, ...]:
    parts = owner_prompt_parts(actor_start, prop_start, size, mode=mode, registered_parts=registered_parts)
    return tuple(part.prompt for part in parts)


def merge_owner_regions(root: Path, parts: Sequence[OwnerPart], regions: Sequence[Region], size: Size):
    """Union verified visible predictions within each owner. Cross-owner intersections stay intact."""
    owners = {part.prompt.id: part.owner for part in parts}
    if len(owners) != len(parts) or len(regions) != len(owners) or {r.id for r in regions} != owners.keys():
        raise ValueError("SAM region IDs differ from requested parts")
    masks = {role: Image.new("L", size) for role in ("actor", "prop")}
    for region in regions:
        with Image.open(BytesIO(region.mask.read_bytes(root))) as im:
            mask = _binary(im, size)
        if region.state in ("proposed", "estimated"):
            owner = owners[region.id]
            masks[owner] = ImageChops.lighter(masks[owner], mask)
    return masks


@dataclass(frozen=True)
class OwnerTracking:
    grid: SamplingGrid
    prompts: tuple[Prompt, ...]
    initial: Segmentation
    playback: Tracking
    parts: tuple[OwnerPart, ...] = ()

    def owner_masks(self, root: Path, *, frame_index: int | None = None) -> dict[str, Image.Image]:
        """Project the genuine initial segment or playback regions to two independent owner masks."""
        if frame_index is not None and not 0 <= frame_index < len(self.playback.frames):
            raise IndexError("outside SAM playback")
        regions = self.initial.regions if frame_index is None else self.playback.frames[frame_index]
        return merge_owner_regions(root, self.parts, regions, self.grid.working)

    def initial_recall(self, root: Path, targets: Sequence[OwnerPart] = ()) -> dict:
        """Evaluate prompt regions or matched held-out subregions using only the real segment receipt."""
        owners = self.owner_masks(root)
        exclusive = {owner: ImageChops.subtract(mask, owners["prop" if owner == "actor" else "actor"])
                     for owner, mask in owners.items()}
        # A registered part covering the whole entity can legitimately replace its parent ID.
        references = {}
        for part in self.parts:
            old = references.get(part.owner)
            references[part.owner] = part.reference if old is None else ImageChops.lighter(old, part.reference)
        regions = {part.prompt.id: (part.owner, part.reference) for part in (*self.parts, *targets)}
        regions.update({owner: (owner, ref) for owner, ref in references.items()})
        actual = {r.id: r for r in self.initial.regions}
        rows = {}
        for key, (owner, ref) in regions.items():
            truth = ref.resize(self.grid.working, Image.Resampling.NEAREST)
            count = truth.histogram()[255]
            if not count:
                raise ValueError("evaluation region has no pixels on the working grid")
            hits = ImageChops.darker(truth, owners[owner]).histogram()[255]
            exclusive_hits = ImageChops.darker(truth, exclusive[owner]).histogram()[255]
            region = actual.get(key)
            part_hits = None
            if region is not None:
                with Image.open(BytesIO(region.mask.read_bytes(root))) as im:
                    part_hits = ImageChops.darker(truth, im.convert("L")).histogram()[255] if region.state == "proposed" else 0
            rows[key] = dict(target_pixels=count, owner_hits=hits, owner_recall=hits/count,
                             exclusive_hits=exclusive_hits, exclusive_recall=exclusive_hits/count,
                             part_recall=None if part_hits is None else part_hits/count)
        return rows


def track_owners(bridge: SamBridge, frames: Sequence[FileRef], actor_start: Image.Image, prop_start: Image.Image,
                 fps: float, *, working_size: Size | None = None, corrections: Sequence[Correction] = (),
                 mode: PromptMode = "whole", registered_parts: RegisteredParts | None = None,
                 semantics_origin: str | None = None) -> OwnerTracking:
    """Corrections use the declared working grid. The first decoded frame is also initialization context."""
    if not frames:
        raise ValueError("empty video")
    with Image.open(BytesIO(frames[0].read_bytes(bridge.root))) as first:
        grid = SamplingGrid(first.size, working_size) if working_size else SamplingGrid.fit(first.size)
    sources = []
    for ref in frames:
        with Image.open(BytesIO(ref.read_bytes(bridge.root))) as im:
            if im.format != "PNG" or im.size != grid.native or im.n_frames != 1:
                raise ValueError("native PNG dimensions or format changed")
            if grid.working != grid.native:
                buf = BytesIO()
                im.convert("RGBA").resize(grid.working, Image.Resampling.BOX).save(buf, format="PNG")
                ref = _blob(bridge.root, buf.getvalue(), "png")
        sources.append(ref)
    parts = owner_prompt_parts(actor_start, prop_start, grid.working, mode=mode, registered_parts=registered_parts)
    prompts = tuple(p.prompt for p in parts)
    if mode == "registered-parts" and not (semantics_origin and semantics_origin.strip()):
        raise ValueError("registered parts require an explicit semantics_origin")
    origin = semantics_origin or ("alpha of registered independent actor/prop originals" if mode == "whole"
                                  else "first-state independent RGB and alpha: thin protrusions and local colour contrast")
    initial = bridge.segment(sources[0], prompts, semantics_origin=origin)
    playback = bridge.track(initial, tuple(sources), fps, corrections=tuple(corrections))
    return OwnerTracking(grid, prompts, initial, playback, parts)


def _masked(image, mask):
    return Image.composite(image, Image.new(image.mode, image.size), mask)


def _alpha(image):
    return visible_mask(image.convert("RGBA"))


@dataclass(frozen=True)
class Observation:
    foreground: Image.Image
    measured: VisibleLayers


def measure_visible(decoded: Image.Image, actor: Image.Image, prop: Image.Image,
                    foreground_witness: Image.Image) -> Observation:
    """Retain raw SAM ownership, including false positives. A separate foreground
    witness also retains material both predictions missed as unassigned evidence.
    """
    rgba = decoded.convert("RGBA")
    a,p,w = (_binary(s,rgba.size) for s in (actor,prop,foreground_witness))
    union = ImageChops.lighter(ImageChops.lighter(a,p),w)
    fg = _masked(rgba,union)
    return Observation(fg, split_visible(fg,a,p))


def project_visible(observation: Observation, grid: Size) -> Observation:
    """Area sample the *separate* source colours. Mixed cells without an exclusive
    half-cell owner stay unresolved; they never borrow a neighbouring owner's RGB.
    """
    source,a,p = pixelize_frames((observation.foreground, observation.measured.actor,
                                  observation.measured.prop), grid)
    am,pm = _alpha(a),_alpha(p)
    # An exact tie with previously unowned material is not an ownership vote either.
    unknown = observation.measured.unresolved
    if (am.getbbox() or pm.getbbox()) and unknown.getbbox():
        projected, = pixelize_frames((_masked(observation.foreground,unknown),), grid)
        uncertain = _alpha(projected)
        am,pm = ImageChops.subtract(am,uncertain),ImageChops.subtract(pm,uncertain)
    source = Image.composite(a,source,ImageChops.subtract(am,pm))
    source = Image.composite(p,source,ImageChops.subtract(pm,am))
    return Observation(source, split_visible(source,am,pm))


def translate_observation(observation: Observation, xy: tuple[int,int]) -> Observation:
    """Move all ownership planes together, without clipping, rewriting RGB or changing the source."""
    def move(image):
        canvas = Image.new(image.mode,image.size)
        bounds = image.getbbox()
        if bounds and (bounds[0]+xy[0]<0 or bounds[1]+xy[1]<0 or
                       bounds[2]+xy[0]>image.width or bounds[3]+xy[1]>image.height):
            raise ValueError("registration would clip measured pixels")
        canvas.paste(image,xy)
        return canvas
    m = observation.measured
    return Observation(move(observation.foreground),VisibleLayers(move(m.actor),move(m.prop),move(m.unresolved)))


def calibrate_stage(observations: Sequence[Observation], registered_first: Image.Image, *,
                    budget: L1Budget) -> tuple[L1Alignment, tuple[Observation,...]]:
    """Fit one translation to the first composite silhouette. Preserve the original PTS;
    missing pixels on a single role are not evidence for moving the whole stage.
    """
    if not observations or registered_first.size != observations[0].foreground.size:
        raise ValueError("a registered first composite on the playback stage is required")
    frames = [o.foreground for o in observations]
    source, target = _alpha(frames[0]), _alpha(registered_first)
    if not source.getbbox() or not target.getbbox():
        shift = (0,0)
    else:
        # Clipping bounds depend on *every* playback frame, including the last.
        extent = source
        for frame in frames[1:]:
            extent = ImageChops.lighter(extent,_alpha(frame))
        left,top,right,bottom = extent.getbbox()
        options = []
        for dx in range(max(-left,-budget.max_shift_px),min(source.width-right,budget.max_shift_px)+1):
            remaining = budget.max_shift_px-abs(dx)
            for dy in range(max(-top,-remaining),min(source.height-bottom,remaining)+1):
                candidate = Image.new("L",source.size)
                candidate.paste(source,(dx,dy))
                common = ImageChops.darker(candidate,target).histogram()[255]
                # Source and target areas are fixed; maximizing intersection also maximizes IoU.
                options.append((-common,abs(dx)+abs(dy),abs(dy),dx,dy))
        shift = min(options)[-2:]
    result = align_l1(frames,budget=budget,shift_xy_px=shift)
    return result, tuple(translate_observation(o,shift) for o in observations)


@dataclass(frozen=True)
class PropPriors:
    """Independent registered originals. For geometry, stationary is an explicit
    physical-material mask; coincident start/end silhouettes alone are insufficient.
    """
    initial: Image.Image
    terminal: Image.Image
    kind: Literal["geometry","appearance"]
    stationary: Image.Image

    def __post_init__(self):
        if (self.initial.mode != "RGBA" or self.terminal.mode != "RGBA" or self.initial.size != self.terminal.size
                or self.kind not in ("geometry","appearance")):
            raise ValueError("expected registered RGBA prop originals and a known state transition")
        _binary(self.stationary,self.initial.size)

    def material(self, state):
        if state not in ("initial","terminal","unknown"):
            raise ValueError("unregistered state")
        donor = self.terminal if state == "terminal" else self.initial
        opaque = donor.getchannel("A").point([0]*255+[255])
        region = ImageChops.darker(_binary(self.stationary,donor.size),opaque)
        if state == "unknown":
            return donor, Image.new("L",donor.size)
        if self.kind == "geometry":
            changed = detect_static_changes(self.initial,self.terminal,region)
            region = ImageChops.subtract(region,changed)
        return donor, region


@dataclass(frozen=True)
class RepairedFrame:
    layers: VisibleLayers
    cleaned: VisibleLayers
    claims: dict[str, Image.Image]
    hole_fill: Image.Image
    lock: Image.Image
    static_changes: Image.Image
    static_writes: Image.Image
    applied_to_measured_tracks: Literal[False] = field(default=False, init=False)


def repair_frame(observation: Observation, actor_reference: Image.Image, priors: PropPriors, *,
                 state: Literal["initial","terminal","unknown"], confirmed_hidden: Image.Image,
                 visibility_window: Sequence[Image.Image | None], sweep: Image.Image, guard_px: int = 1,
                 isolation_px: float = 2, seam_px: float = 2, rgb_margin: float = 12,
                 palettes: EntityPalettes | None = None, allowed_new: Image.Image | None = None) -> RepairedFrame:
    """A third-account copy, on the registered grid. Hidden fills and visible L_t writes
    are disjoint, even when callers supply an overly permissive visibility observation.
    """
    donor,static = priors.material(state)
    if allowed_new is not None and palettes is None:
        raise ValueError("an active colour mask requires entity palettes")
    new = _binary(allowed_new,donor.size) if allowed_new is not None else Image.new("L",donor.size)
    if state != "terminal" and new.getbbox():
        raise ValueError("new prop colors require an active terminal appearance")
    if palettes is not None:
        static = ImageChops.subtract(static,palettes.prop_veto(donor,static,new))
    m = observation.measured
    repair = clean_unresolved(observation.foreground,m,actor_reference,donor,
                              isolation_px=isolation_px,seam_px=seam_px,rgb_margin=rgb_margin)
    c = repair.layers
    hidden = ImageChops.darker(_binary(confirmed_hidden,donor.size),static)
    hidden = ImageChops.darker(hidden,_alpha(m.actor))
    filled,holes = restore_hidden_prop(c,donor,hidden)
    barred = ImageChops.lighter(_binary(sweep,donor.size),ImageChops.lighter(_alpha(c.actor),m.unresolved))
    if palettes is not None:
        # Even geometrically persistent SAM prop labels can cover a hand or out-of-gamut material.
        barred = ImageChops.lighter(barred,palettes.prop_veto(observation.foreground,static,new))
    window = list(visibility_window)
    if window and window[-1] is not None:
        window[-1] = ImageChops.darker(_binary(window[-1],donor.size),_alpha(m.prop))
    lock = safe_static_mask(static,window,occluder_mask=barred,guard_px=guard_px)
    changes = detect_static_changes(donor,filled,static)
    repaired = restore_static(donor,filled,static,window,occluder_mask=barred,guard_px=guard_px)
    return RepairedFrame(VisibleLayers(c.actor,repaired,c.unresolved),c,repair.claimed_masks,holes,lock,
                         changes, ImageChops.darker(changes,lock))


class EntityPalettes:
    """Classify unquantized source colours. Counts are exclusive within a region.
    An approved new prop colour needs both its active phase and its spatial mask.
    """
    def __init__(self, actor: Image.Image, prop: Image.Image, *, new: Collection[RGB] = (), tolerance: float = 0):
        if not isfinite(tolerance) or tolerance < 0:
            raise ValueError("invalid palette tolerance")
        sets = (palette(actor),palette(prop),set(new))
        if not sets[0] or not sets[1] or any(len(c)!=3 or any(type(x) is not int or not 0<=x<=255 for x in c) for c in sets[2]):
            raise ValueError("missing entity palette or invalid RGB")
        swatches = [sorted(s) for s in sets]
        lookups = [palette_search(s) if s else None for s in swatches]

        @lru_cache(maxsize=65536)
        def membership(rgb):
            exact = tuple(rgb in s for s in sets)
            if any(exact):
                return exact
            return tuple(find is not None and dist(rgb,s[find(rgb)])<=tolerance for find,s in zip(lookups,swatches))
        self._membership = membership

    def prop_veto(self, image: Image.Image, region: Image.Image, allowed_new: Image.Image) -> Image.Image:
        """Pixels that are not affirmative evidence of registered prop material."""
        selection = _binary(region,image.size)
        new = _binary(allowed_new,image.size).load()
        pixels = image.convert("RGBA").load()
        out = Image.new("L",image.size)
        bounds = selection.getbbox()
        if bounds:
            mask,dst = selection.load(),out.load()
            for y in range(bounds[1],bounds[3]):
                for x in range(bounds[0],bounds[2]):
                    if mask[x,y]:
                        color = pixels[x,y]
                        _,prop,extra = self._membership(color[:3])
                        if not color[3] or not (prop or (extra and new[x,y])):
                            dst[x,y] = 255
        return out

    def count(self, image: Image.Image, region: Image.Image, owner: Literal["actor","prop","contact","unassigned"],
              allowed_new: Image.Image) -> dict[str,int]:
        if owner not in ("actor","prop","contact","unassigned"):
            raise ValueError("unknown ownership")
        size = image.size
        area = ImageChops.darker(_binary(region,size),_alpha(image))
        permitted = ImageChops.darker(area,_binary(allowed_new,size))
        counts = dict(pixels=0, allowed=0, cross_entity=0, out_of_palette=0, disallowed_new=0, unassigned=0)
        rgba = image.convert("RGBA")
        for mask,new_ok in ((ImageChops.subtract(area,permitted),False),(permitted,True)):
            crop = mask.getbbox()
            if not crop:
                continue
            sample = _masked(rgba.crop(crop),mask.crop(crop))
            for n,c in sample.getcolors(sample.width*sample.height):
                if not c[3]:
                    continue
                a,p,new = self._membership(c[:3])
                prop_ok = p or (new and new_ok)
                if owner == "unassigned":
                    bucket = "unassigned" if (a or prop_ok) else ("disallowed_new" if new else "out_of_palette")
                elif (a and owner in ("actor","contact")) or (prop_ok and owner in ("prop","contact")):
                    bucket = "allowed"
                elif (owner=="prop" and a) or (owner=="actor" and prop_ok):
                    bucket = "cross_entity"
                else:
                    bucket = "disallowed_new" if new else "out_of_palette"
                counts[bucket] += n
                counts["pixels"] += n
        return counts

    def inspect(self, observed: Observation, delivered: VisibleLayers, *, contact_boundary: Image.Image,
                allowed_new: Image.Image, boundary_radius_px: int = 2) -> dict:
        """Only unresolved contact pixels receive the union exception. Amodal output
        layers are tested independently, including the newly reconstructed material.
        """
        m = observed.measured
        if type(boundary_radius_px) is not int or boundary_radius_px < 0:
            raise ValueError("invalid contact radius")
        contact = ImageChops.darker(m.unresolved,_binary(contact_boundary,m.unresolved.size))
        for role in (m.actor,m.prop):
            vicinity = _alpha(role)
            if boundary_radius_px:
                vicinity = vicinity.filter(ImageFilter.MaxFilter(2*boundary_radius_px+1))
            contact = ImageChops.darker(contact,vicinity)
        return {"visible_ownership":{
            "actor":self.count(m.actor,_alpha(m.actor),"actor",allowed_new),
            "prop":self.count(m.prop,_alpha(m.prop),"prop",allowed_new),
            "contact":self.count(observed.foreground,contact,"contact",allowed_new),
            "unassigned":self.count(observed.foreground,ImageChops.subtract(m.unresolved,contact),"unassigned",allowed_new)},
            "independent_tracks":{owner:self.count(image,_alpha(image),owner,allowed_new)
                                  for owner,image in (("actor",delivered.actor),("prop",delivered.prop))}}


def alpha_sweep(frames):
    """Union of occupied cells over the specified stream, before any GIF quantization."""
    mask = visible_mask(frames[0])
    for frame in frames[1:]:
        mask = ImageChops.lighter(mask, visible_mask(frame))
    return mask


def export_dual_tracks(target: Path, tracks: Sequence[VisibleLayers], merged: Sequence[Image.Image],
                       independent_terminal: Image.Image, *, native_size: Size, source_indices: Sequence[int],
                       pts_seconds: Sequence[float], fps: float, ground_y: int,
                       actor_origins: tuple[tuple[int,int], tuple[int,int]], sweep: Image.Image,
                       verdict: Literal["PASS_DUAL_TRACK","FALLBACK_MERGED"],
                       raw_comparator: Sequence[Image.Image] | None = None,
                       clean_native_sweep: Image.Image | None = None,
                       color_focus=None,
                       merged_source: Literal[
                           "recomposited_dual_tracks",
                           "purified_merged_fallback",
                           "legacy_observed_foreground",
                       ] | None = None,
                       hold_ticks: Sequence[int] | None = None,
                       base_hz: int | None = None,
                       clock_version: int | None = None) -> Path:
    """Atomically publish the four-part contract and its verdict-faithful merged track.
    PTS and indices address the original video, including repeated delivery slots.
    Optional ``raw_comparator`` retains raw unpurified foreground observation separately
    for audit comparison without replacing ``merged_comparator`` or ``preview.gif``.
    """
    size = independent_terminal.size
    if (independent_terminal.mode!="RGBA" or not tracks or not 0 < fps <= 240
            or type(ground_y) is not int or not 0 <= ground_y <= size[1]
            or len(native_size)!=2 or not all(type(v) is int and v>0 for v in native_size)
            or len(actor_origins)!=2 or any(len(p)!=2 or any(type(v) is not int for v in p) for p in actor_origins)
            or verdict not in ("PASS_DUAL_TRACK","FALLBACK_MERGED")
            or not len(tracks)==len(merged)==len(source_indices)==len(pts_seconds)
            or any(type(i) is not int or i<0 for i in source_indices) or sorted(source_indices)!=list(source_indices)
            or any(not isfinite(t) or t<0 for t in pts_seconds) or sorted(pts_seconds)!=list(pts_seconds)
            or any((a==b)!=(t==u) for a,b,t,u in zip(source_indices,source_indices[1:],pts_seconds,pts_seconds[1:]))
            or any(im.mode!="RGBA" or im.size!=size for row,im0 in zip(tracks,merged) for im in (row.actor,row.prop,im0))):
        raise ValueError("tracks, independent endpoint and playback clock must share one stage")
    if raw_comparator is not None:
        if len(raw_comparator) != len(tracks) or any(im.mode != "RGBA" or im.size != size for im in raw_comparator):
            raise ValueError("raw comparator frames must share the stage size and RGBA mode")
    if merged_source is not None and merged_source not in (
        "recomposited_dual_tracks",
        "purified_merged_fallback",
        "legacy_observed_foreground",
    ):
        raise ValueError("invalid merged_source")
    is_v2 = hold_ticks is not None
    v2_clock: dict[str, Any] = {}
    if is_v2:
        from ..event_archive import merged_branch
        if merged_source != merged_branch(verdict):
            raise ValueError("coip-dual-track-v2 merged_source must match verdict")
        cv = 1 if clock_version is None else clock_version
        if type(cv) is not int or cv != 1:
            raise ValueError("coip-dual-track-v2 requires clock_version=1")
        hz = int(fps) if base_hz is None else base_hz
        if type(fps) not in (int, float) or type(hz) is not int or hz != 24 or fps != hz:
            raise ValueError("coip-dual-track-v2 requires canonical base_hz == fps == 24")
        holds = list(hold_ticks)
        if len(holds) != len(tracks) or any(type(h) is not int or h < 1 for h in holds):
            raise ValueError("coip-dual-track-v2 requires positive integer hold_ticks matching frame count")
        total = sum(holds)
        if total not in (24, 48):
            raise ValueError("coip-dual-track-v2 requires canonical total_ticks in {24, 48}")
        if any(b <= a for a, b in zip(source_indices, source_indices[1:])):
            raise ValueError("coip-dual-track-v2 requires strictly increasing source_indices")
        if any(b <= a for a, b in zip(pts_seconds, pts_seconds[1:])):
            raise ValueError("coip-dual-track-v2 requires strictly increasing pts_seconds")
        v2_clock = dict(
            clock_version=1,
            base_hz=hz,
            total_ticks=total,
            hold_ticks=holds,
            frame_durations=list(holds),
        )
        fps = hz
    elif base_hz is not None or clock_version is not None:
        raise ValueError("base_hz/clock_version require hold_ticks for coip-dual-track-v2")
    _binary(sweep,size)
    def encode(im):
        buf = BytesIO()
        im.save(buf,format="PNG")
        return buf.getvalue()
    target = Path(target)
    target.parent.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(prefix=".dual-",dir=target.parent) as tmp:
        pkg = Path(tmp)/"package"
        playbacks = {}
        role_streams: list[tuple[str, Any]] = [
            ("actor", (r.actor for r in tracks)),
            ("prop", (r.prop for r in tracks)),
            ("merged", merged),
        ]
        if raw_comparator is not None:
            role_streams.append(("raw_observed", raw_comparator))
        for key,ims in role_streams:
            priority = []
            if key in ("merged", "prop") and color_focus is not None:
                # Reserve the terminal colors first, then transient highlights on this track.
                import numpy as np
                stream = merged if key == "merged" else [row.prop for row in tracks]
                for pic in reversed(stream):
                    rgba = np.asarray(pic)
                    active = color_focus & (rgba[..., 3] > 0)
                    colors, counts = np.unique(rgba[active, :3], axis=0, return_counts=True)
                    for i in np.argsort(-counts):
                        color = tuple(map(int, colors[i]))
                        if color not in priority:
                            priority.append(color)
                        if len(priority) == 32:
                            break
                    if len(priority) == 32:
                        break
            files = write_sprite_files(
                pkg/key,
                (encode(im) for im in ims),
                fps,
                priority_colors=priority,
                hold_ticks=v2_clock["hold_ticks"] if is_v2 else None,
                base_hz=v2_clock["base_hz"] if is_v2 else None,
            )
            role_format = "coip-role-playback-v2" if is_v2 else "coip-role-playback-v1"
            playback = dict(format=role_format,role=key,width=size[0],height=size[1],fps=fps,**v2_clock,**files)
            path = pkg/key/"manifest.json"
            path.write_text(json.dumps(playback,indent=2,allow_nan=False)+"\n",encoding="utf8")
            playbacks[key] = FileRef.capture(pkg,path).model_dump()
        uncertain = pkg/"uncertainty"
        uncertain.mkdir()
        masks = []
        for i,row in enumerate(tracks,1):
            path = uncertain/f"{i:04}.png"
            _binary(row.unresolved,size).save(path)
            masks.append(FileRef.capture(pkg,path).model_dump())
        independent_terminal.save(pkg/"prop-terminal.png")
        sweep.save(pkg/"sweep.png")
        start,end = actor_origins
        stage = dict(size=list(size),native_size=list(native_size),native_pixels_per_stage_pixel=[n/s for n,s in zip(native_size,size)],
                     ground_y_exclusive=ground_y,actor_origin_start=list(start),actor_origin_end=list(end),
                     actor_delta=[v-u for u,v in zip(start,end,strict=True)],fps=fps,
                     source_indices=list(source_indices),pts_seconds=list(pts_seconds),
                     **v2_clock,
                     sweep=FileRef.capture(pkg,pkg/"sweep.png").model_dump())
        if clean_native_sweep is not None:
            # Keep the original registered observation intact for older consumers.
            regions = {"observed": "sweep"}
            for key, mask in (("clean_native", clean_native_sweep), ("playback", alpha_sweep(merged))):
                file = pkg / f"sweep-{key}.png"
                _binary(mask, size).save(file)
                regions[key] = FileRef.capture(pkg, file).model_dump()
            stage["sweep_regions"] = regions
        (pkg/"stage.json").write_text(json.dumps(stage,indent=2,allow_nan=False)+"\n",encoding="utf8")
        pkg_format = "coip-dual-track-v2" if is_v2 else "coip-dual-track-v1"
        manifest = dict(format=pkg_format,verdict=verdict,F_A=playbacks["actor"],F_P=playbacks["prop"],
                        merged_comparator=playbacks["merged"],uncertainty=masks,
                        P_S1=FileRef.capture(pkg,pkg/"prop-terminal.png").model_dump(),
                        S=FileRef.capture(pkg,pkg/"stage.json").model_dump(),applied_to_measured_tracks=False,
                        **v2_clock)
        def status(role):
            if verdict == "PASS_DUAL_TRACK":
                return "playable"
            if any(getattr(layer, role).getchannel("A").getbbox() for layer in tracks):
                return "diagnostic_only"
            return "empty_placeholder"
        manifest.update(dual_tracks_playable=verdict == "PASS_DUAL_TRACK",
                        actor_track_status=status("actor"), prop_track_status=status("prop"),
                        uncertainty_semantics="ownership_audit_only", terminal_requires_actor_restore=True)
        if raw_comparator is not None:
            manifest["raw_observed_comparator"] = playbacks["raw_observed"]
        if merged_source is not None:
            manifest["merged_source"] = merged_source
        (pkg/"manifest.json").write_text(json.dumps(manifest,indent=2,allow_nan=False)+"\n",encoding="utf8")
        if target.exists():
            raise FileExistsError("choose a new delivery directory")
        pkg.rename(target)
    return target/"manifest.json"
