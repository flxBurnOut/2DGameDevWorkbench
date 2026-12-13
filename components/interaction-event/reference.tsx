'use client';
/* oxlint-disable next/no-img-element -- Local pixel art uses exact grid coordinates. */
import { useEffect, useRef, useState } from 'react';
import { Upload, Library } from 'lucide-react';
import {
  eventCall,
  selectEventAsset,
  imageUrl,
  type Art,
  type Role,
  type Source,
  type Box,
  type Point,
} from './client';

const names: Record<Role, string> = {
  actor: '角色',
  prop: '交互物',
  terminal: '物件终态',
  surface_reference: '底面参考图',
};
type Props = {
  role: Role;
  art?: Art;
  binding?: Source;
  otherBox?: Box | null;
  locked: boolean;
  allowBox?: boolean;
  onSelect: (art: Art) => void;
  onBox: (binding: Source) => void;
  onError: (message: string) => void;
  onStart: () => void;
  onCancel: () => void;
};

type Asset = {
  id: string;
  title: string;
  previewUrl: string;
  primaryMime?: string | null;
};

function LibraryPicker({
  role,
  onSelect,
  close,
}: {
  role: Role;
  onSelect: (art: Art) => void;
  close: () => void;
}) {
  const [items, setItems] = useState<Asset[]>([]);
  const [query, setQuery] = useState('');
  const [offset, setOffset] = useState(0);
  const [more, setMore] = useState(false);
  const [loading, setLoading] = useState(true);
  const [pending, setPending] = useState<Asset>();
  const [error, setError] = useState('');
  const [reload, setReload] = useState(0);
  const dialog = useRef<HTMLDialogElement>(null);
  const selection = useRef<AbortController | null>(null);
  useEffect(() => {
    dialog.current?.showModal();
    return () => selection.current?.abort();
  }, []);
  useEffect(() => {
    const abort = new AbortController();
    const params = new URLSearchParams({
      kind: role === 'actor' ? 'character' : 'prop',
      query,
      limit: '20',
      offset: String(offset),
      availability: 'available',
    });
    const signal = AbortSignal.any([abort.signal, AbortSignal.timeout(30000)]);
    async function load() {
      setLoading(true);
      setError('');
      setItems([]);
      setMore(false);
      try {
        const res = await fetch('/api/workbench/assets?' + params, {
          signal,
          cache: 'no-store',
        });
        const value = (await res.json()) as {
          assets: Asset[];
          nextOffset: number | null;
        };
        if (!res.ok || !Array.isArray(value.assets)) throw new Error();
        if (!signal.aborted) {
          setItems(value.assets);
          setMore(value.nextOffset != null);
        }
      } catch {
        if (!abort.signal.aborted)
          setError('资产库暂时无法读取，请检查本机工作台服务。');
      } finally {
        if (!abort.signal.aborted) setLoading(false);
      }
    }
    void load();
    return () => abort.abort();
  }, [role, query, offset, reload]);

  async function select(asset: Asset) {
    if (selection.current) return;
    const abort = new AbortController();
    selection.current = abort;
    const signal = AbortSignal.any([abort.signal, AbortSignal.timeout(30000)]);
    setPending(asset);
    setError('');
    try {
      const art = await selectEventAsset(role, asset.id, signal);
      if (!signal.aborted) onSelect(art);
    } catch (err) {
      if (!abort.signal.aborted) {
        setError(
          signal.aborted
            ? '读取素材超时，请检查本机服务后再选。'
            : (err as Error).message,
        );
      }
    } finally {
      selection.current = null;
      if (!abort.signal.aborted) setPending(undefined);
    }
  }
  function dismiss() {
    selection.current?.abort();
    close();
  }
  return (
    <dialog
      className="ev-dialog"
      ref={dialog}
      aria-label={'选择' + names[role] + '原图'}
      onCancel={(e) => {
        e.preventDefault();
        dismiss();
      }}
    >
      <div className="ev-line">
        <h2>选择{names[role]}原图</h2>
        <button type="button" className="wb-button" onClick={dismiss}>
          关闭
        </button>
      </div>
      <input
        type="search"
        placeholder="搜索资产库"
        disabled={!!pending}
        value={query}
        onChange={(e) => {
          setQuery(e.target.value);
          setOffset(0);
        }}
      />
      {error && (
        <div className="ev-line ev-warning" role="alert">
          <span>{error}</span>
          <button
            type="button"
            className="wb-button"
            onClick={() => setReload((v) => v + 1)}
          >
            刷新列表
          </button>
        </div>
      )}
      {loading ? (
        <output>正在读取资产库…</output>
      ) : pending ? (
        <output>正在读取「{pending.title}」…</output>
      ) : (
        !error && !items.length && <p>未找到匹配的素材，可直接导入透明 PNG。</p>
      )}
      <div className="ev-items">
        {items.map((a) => {
          const unsupported = !!a.primaryMime && a.primaryMime !== 'image/png';
          return (
            <button
              type="button"
              key={a.id}
              onClick={() => void select(a)}
              aria-busy={pending?.id === a.id}
              disabled={!!pending || unsupported}
            >
              <img alt="" src={a.previewUrl} />
              {a.title}
              {unsupported && <small>仅支持透明 PNG</small>}
            </button>
          );
        })}
      </div>
      {(more || offset > 0) && (
        <div className="ev-line">
          <button
            type="button"
            className="wb-button"
            disabled={loading || !!pending || !offset}
            onClick={() => setOffset(offset - 20)}
          >
            上一页
          </button>
          <button
            type="button"
            className="wb-button"
            disabled={loading || !!pending || !more}
            onClick={() => setOffset(offset + 20)}
          >
            下一页
          </button>
        </div>
      )}
    </dialog>
  );
}

export function Reference({
  role,
  art,
  binding,
  otherBox,
  locked,
  allowBox,
  onBox,
  onSelect,
  onError,
  onStart,
  onCancel,
}: Props) {
  const [library, setLibrary] = useState(false);
  const file = useRef<HTMLInputElement>(null);
  const drag = useRef<{ start: Point; box: Box; move: boolean } | null>(null);
  async function upload(f: File) {
    onStart();
    try {
      if (f.size > 8 * 1024 * 1024)
        throw new Error('请导入 8 MB 以内的透明 PNG');
      const png = await new Promise<string>((resolve, reject) => {
        const read = new FileReader();
        read.onload = () =>
          typeof read.result === 'string'
            ? resolve(read.result.split(',')[1])
            : reject(new Error('无法读取图片'));
        read.onerror = () => reject(new Error('文件读取失败'));
        read.readAsDataURL(f);
      });
      onSelect(await eventCall<Art>({ operation: 'reference', role, png }));
    } catch (err) {
      onError((err as Error).message);
      onCancel();
    }
  }
  const point = (e: React.PointerEvent<HTMLDivElement>): Point => {
    const rect = e.currentTarget.getBoundingClientRect();
    const coord = (v: number, n: number) =>
      Math.max(0, Math.min(n - 1, Math.floor(v * n)));
    return [
      coord((e.clientX - rect.left) / rect.width, art!.width),
      coord((e.clientY - rect.top) / rect.height, art!.height),
    ];
  };
  const edit = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!drag.current || !art || !binding || locked) return;
    const {
      start: [x, y],
      box: [l, t, r, b],
      move,
    } = drag.current;
    const [a, c] = point(e);
    const dx = Math.max(-l, Math.min(a - x, art.width - r)),
      dy = Math.max(-t, Math.min(c - y, art.height - b));
    const box: Box = move
      ? [l + dx, t + dy, r + dx, b + dy]
      : [
          Math.min(x, a),
          Math.min(y, c),
          Math.max(x, a) + 1,
          Math.max(y, c) + 1,
        ];
    onBox({ ...binding, box, part: null });
  };
  const box = binding?.box;
  const fixedGrid = allowBox
    ? false
    : role === 'terminal' || role === 'surface_reference';
  return (
    <div className="ev-ref">
      <div className="ev-line">
        <strong>{names[role]}</strong>
        {art && (
          <small>
            {art.width}×{art.height}
          </small>
        )}
      </div>
      {art && box && binding ? (
        <>
          <div
            className="ev-draw ev-checker"
            data-role={role}
            aria-label={names[role] + '部件框'}
            style={{ aspectRatio: art.width + '/' + art.height }}
            onPointerDown={(e) => {
              if (locked || fixedGrid) return;
              e.currentTarget.setPointerCapture(e.pointerId);
              drag.current = {
                start: point(e),
                box,
                move:
                  (e.target as HTMLElement).hasAttribute('data-box') &&
                  !e.shiftKey,
              };
            }}
            onPointerMove={edit}
            onPointerUp={(e) => {
              if (drag.current) {
                edit(e);
                drag.current = null;
              }
            }}
            onPointerCancel={() => {
              drag.current = null;
            }}
          >
            <img alt={names[role]} draggable={false} src={imageUrl(art.png)} />
            {otherBox && (
              <i
                aria-hidden="true"
                style={{
                  position: 'absolute',
                  border: '1px dashed var(--theme-accent)',
                  pointerEvents: 'none',
                  left: (otherBox[0] / art.width) * 100 + '%',
                  top: (otherBox[1] / art.height) * 100 + '%',
                  width: ((otherBox[2] - otherBox[0]) / art.width) * 100 + '%',
                  height: ((otherBox[3] - otherBox[1]) / art.height) * 100 + '%',
                }}
              />
            )}
            {!fixedGrid && (
              <i
                data-box=""
                style={{
                  left: (box[0] / art.width) * 100 + '%',
                  top: (box[1] / art.height) * 100 + '%',
                  width: ((box[2] - box[0]) / art.width) * 100 + '%',
                  height: ((box[3] - box[1]) / art.height) * 100 + '%',
                }}
              />
            )}
          </div>
          {!fixedGrid && (
            <>
              <select
                aria-label={names[role] + '部件'}
                value={binding.part || ''}
                disabled={locked}
                onChange={(e) =>
                  onBox({
                    ...binding,
                    part: e.target.value || null,
                    box: art.parts[e.target.value]?.box || art.box,
                  })
                }
              >
                <option value="">
                  {binding.part ? '重置框选' : '当前框选'}
                </option>
                {Object.entries(art.parts).map(([id, p]) => (
                  <option key={id} value={id}>
                    {p.name}
                  </option>
                ))}
              </select>
              <small>
                {art.cache ? '已复用部件结构' : '轮廓定位'} · {box.join(', ')}
              </small>
            </>
          )}
        </>
      ) : (
        <div className="ev-empty ev-checker">
          {role === 'actor' ? '角色透明 PNG' : '物件透明 PNG'}
        </div>
      )}
      {!locked && (
        <div className="ev-actions">
          <input
            hidden
            type="file"
            accept="image/png"
            aria-label={'导入' + names[role]}
            ref={file}
            onChange={(e) => {
              const f = e.target.files?.[0];
              if (f) void upload(f);
              e.target.value = '';
            }}
          />
          <button className="wb-button" onClick={() => file.current?.click()}>
            <Upload size={14} />
            导入
          </button>
          <button
            className="wb-button"
            onClick={() => {
              setLibrary(true);
            }}
          >
            <Library size={14} />
            资产库
          </button>
        </div>
      )}
      {library && (
        <LibraryPicker
          role={role}
          onSelect={(next) => {
            setLibrary(false);
            onSelect(next);
          }}
          close={() => setLibrary(false)}
        />
      )}
    </div>
  );
}
