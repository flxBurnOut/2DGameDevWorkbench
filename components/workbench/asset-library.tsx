'use client';
/* oxlint-disable next/no-img-element -- Preserve animated asset previews. */
/* oxlint-disable next/no-html-link-for-pages -- Native links use the workbench draft guard. */
import { useEffect, useRef, useState } from 'react';
import { toast } from '@/components/ui/toast';
import { assetLocationHref, readAssetLocation, type AssetLocation } from '@/lib/workbench/asset-navigation';
import { AssetPackageImport } from './lazy-dialogs';
import {offerGodotExport} from '@/lib/workbench/godot-export';
import { importLink, purposesFor } from '@/lib/workbench/asset-import';
import { operationLabel } from '@/lib/workbench/work-items';
import { NativeSelect, NativeSelectOption } from '@/components/ui/native-select';
import { ImageEditWorkspace } from '@/components/image-edit/lazy-image-edit-workspace';
import { clearImageEditNavigation, readImageEditNavigation, writeImageEditNavigation, type ImageEditNavigation } from '@/features/image-edit/navigation';

type Asset = {
  trashedAt?: string;
  id: string;
  title: string;
  kind: string;
  origin?: string;
  attachmentOnly?: boolean;
  primaryMime?: string | null;
  statusLabel: string;
  availability: string;
  previewKind?: string;
  previewUrl: string;
  viewPath: string;
  editorPath?: string;
  candidateIndex?: number;
  candidateCount?: number;
  frameCount?: number;
  width?: number;
  height?: number;
  updatedAt?: string;
  hasArtwork?: boolean;
  files?: { key: string; path: string; available: boolean; sha256?: string }[];
  readiness?: { issues: string[]; godotPackageAvailable?: boolean };
  revision?: string;
  createdAt?: string;
  history?: { taskId: string; operation: string; createdAt: string; status: string; viewPath: string }[];
};
type Catalog = {
  assets: Asset[];
  total: number;
  nextOffset: number | null;
  snapshot: string;
  coverage: { complete: boolean; note: string; issues: { message: string }[] };
};
const labels: Record<string, string> = {
  character: '角色原图',
  prop: '物品原图',
  animation: '动画',
  event: '交互事件',
  interactable: '交互物',
};

export function AssetLibrary() {
  const pageElement = useRef<HTMLElement>(null);
  function scrollHost() { return pageElement.current?.closest<HTMLElement>('.wb-route'); }
  function scrollToPosition(top: number) {
    const host = scrollHost();
    if (host) host.scrollTo({ top }); else window.scrollTo(0, top);
  }
  const [hydrated, setHydrated] = useState(false);
  const [packageOpen, setPackageOpen] = useState(false);
  const [importedIds, setImportedIds] = useState<string[]>([]);
  const [query, setQuery] = useState('');
  const [search, setSearch] = useState('');
  const [kind, setKind] = useState('');
  const [page, setPage] = useState({ offset: 0, snapshot: '' });
  const [reload, setReload] = useState(0);
  const [loading, setLoading] = useState(false);
  const [catalog, setCatalog] = useState<Catalog | null>(null);
  const [assetId, setAssetId] = useState('');
  const [asset, setAsset] = useState<Asset | null>(null);
  const [selected, setSelected] = useState<Asset[]>([]);
  const [scope, setScope] = useState<'active' | 'trashed'>('active');
  const [pending, setPending] = useState<{ operation: 'trash' | 'restore'; assets: Asset[] } | null>(null);
  const [managing, setManaging] = useState(false);
  const [error, setError] = useState('');
  const [exporting, setExporting] = useState(false);
  const [notice, setNotice] = useState('');
  const [failedPreviews, setFailedPreviews] = useState<string[]>([]);
  const [localEditTask, setLocalEditTask] = useState<string | null>(null);
  const [editNavigation, setEditNavigation] = useState<ImageEditNavigation | null>(null);
  function applyLocation(value: AssetLocation) {
    setQuery(value.query); setSearch(value.query); setKind(value.kind);
    setScope(value.scope); setPage({ offset: value.offset, snapshot: value.snapshot });
    setAssetId(value.asset); setAsset(null); setCatalog(null); setSelected([]);
  }
  const locationState: AssetLocation = { query: search, kind, scope, offset: page.offset, snapshot: page.snapshot, asset: assetId };
  const listHref = assetLocationHref({ ...locationState, asset: '' });
  function updateListing(patch: Partial<AssetLocation>) {
    const next = { ...locationState, ...patch, asset: '' };
    history.pushState(history.state, '', assetLocationHref(next));
    applyLocation(next);
    scrollToPosition(0);
  }
  function editorHref(href: string, id: string) {
    const url = new URL(href, 'http://forge.local');
    url.searchParams.set('returnTo', assetLocationHref({ ...locationState, asset: id }));
    return url.pathname + url.search;
  }
  function rememberScroll() {
    try { sessionStorage.setItem('forge-assets-scroll:' + listHref, String(scrollHost()?.scrollTop ?? window.scrollY)); } catch { /* Storage may be unavailable. */ }
  }
  function closePackages() {
    setPackageOpen(false);
    const url = new URL(location.href); url.searchParams.delete('import');
    history.replaceState(history.state, '', url.pathname + url.search);
  }
  useEffect(() => {
    const sync = () => {
      applyLocation(readAssetLocation(location.search));
      setPackageOpen(new URLSearchParams(location.search).get('import') === 'package');
    };
    sync();
    // oxlint-disable-next-line react/react-compiler -- Browser location is available only after hydration.
    setHydrated(true);
    const navigation = readImageEditNavigation(), selectedAsset = new URLSearchParams(location.search).get('asset');
    if (navigation && selectedAsset?.startsWith('image:')) { setEditNavigation(navigation); setLocalEditTask(selectedAsset.slice(6)); }
    window.addEventListener('popstate', sync);
    return () => window.removeEventListener('popstate', sync);
  }, []);
  useEffect(() => {
    if (!catalog || assetId) return;
    let scroll = 0;
    try { scroll = Number(sessionStorage.getItem('forge-assets-scroll:' + listHref)) || 0; } catch { /* Optional restoration. */ }
    const frame = requestAnimationFrame(() => scrollToPosition(scroll));
    return () => cancelAnimationFrame(frame);
  }, [catalog, assetId, listHref]);
  useEffect(() => {
    if (!hydrated) return;
    const controller = new AbortController();
    const params = assetId
      ? new URLSearchParams({ assetId })
      : new URLSearchParams({
          query: search,
          scope,
          offset: String(page.offset),
          limit: '24',
          ...(kind ? { kind } : {}),
          ...(page.snapshot ? { snapshot: page.snapshot } : {}),
        });
    void (async () => {
      setLoading(true);
      setError('');
      try {
        const response = await fetch(`/api/workbench/assets?${params}`, {
          cache: 'no-store',
          signal: controller.signal,
        });
        const data = (await response.json()) as Catalog & {
          asset: Asset;
          error?: string;
        };
        if (!response.ok)
          throw new Error(
            data.error || '资产目录暂时无法读取，请检查本地服务。',
          );
        if (controller.signal.aborted) return;
        setError('');
        if (assetId) setAsset(data.asset);
        else setCatalog(data);
      } catch (e) {
        if (!controller.signal.aborted) setError((e as Error).message);
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    })();
    return () => controller.abort();
  }, [assetId, search, kind, page, reload, scope, hydrated]);
  async function confirmManagement() {
    if (!pending || managing) return;
    setManaging(true);
    setNotice('');
    try {
      const response = await fetch('/api/workbench/assets/manage', {
        method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ operation: pending.operation, assetIds: pending.assets.map((a) => a.id) }),
      });
      const data = await response.json() as { count: number; error?: string };
      if (!response.ok) throw new Error(data.error || '回收站更新失败，请重试。');
      toast.success(pending.operation === 'trash' ? `已将 ${data.count} 件素材移入回收站` : `已恢复 ${data.count} 件素材`, pending.operation === 'trash' ? '源文件已保留，可在回收站恢复。' : undefined);
      setPending(null);
      setSelected([]);
      updateListing({ offset: 0, snapshot: '' });
      setCatalog(null);
      setAsset(null);
      setReload((v) => v + 1);
    } catch (error) { setNotice((error as Error).message); }
    finally { setManaging(false); }
  }
  async function downloadAssets(ids: string[]) {
    setExporting(true);
    setNotice('');
    try {
      const response = await fetch('/api/workbench/assets/download', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ assetIds: ids }),
      });
      if (!response.ok) {
        const data = (await response.json()) as { error?: string };
        throw new Error(data.error || '素材包暂时无法下载。');
      }
      if (!response.headers.get('content-type')?.includes('application/zip'))
        throw new Error('未收到有效素材包，请刷新页面后重试。');
      const url = URL.createObjectURL(await response.blob());
      const a = document.createElement('a');
      a.href = url;
      a.download = 'forge-assets.zip';
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      toast.success(
        `已下载 ${response.headers.get('x-asset-count') || ids.length} 件资产的素材包`,
        '解压后即可查看和使用。',
      );
    } catch (e) {
      setNotice((e as Error).message);
    } finally {
      setExporting(false);
    }
  }
  function preview(a: Asset) {
    const previewKey = `${a.id}:${a.updatedAt}`;
    return a.previewKind !== 'none' && a.availability === 'available' && !failedPreviews.includes(previewKey) ? (
      <img
        src={a.previewUrl}
        alt={
          a.candidateIndex ? `${a.title} · 候选 ${a.candidateIndex}` : a.title
        }
        className="wb-asset-preview"
        data-detail={Boolean(assetId) || undefined}
        loading="lazy"
        decoding="async"
        onError={() => setFailedPreviews((keys) => keys.includes(previewKey) ? keys : [...keys, previewKey])}
      />
    ) : (
      <div className="wb-asset-placeholder">
        {a.availability === 'missing'
          ? '文件暂不可读取'
          : '交互逻辑 · 在编辑器查看'}
      </div>
    );
  }
  // A library with nothing saved shows one explanation and one action.
  const emptyLibrary = Boolean(catalog && !assetId && catalog.total === 0 && scope === 'active' && !search && !kind);
  const paged = Boolean(catalog && (page.offset > 0 || catalog.nextOffset !== null));
  return (
    <main ref={pageElement} className="wb-page">
      <div className="wb-page-heading">
        <div>
          <h1>{assetId ? '资产详情' : scope === 'trashed' ? '资产回收站' : '资产库'}</h1>
          <p>查找已经保存的素材，整理后交接给游戏项目。</p>
        </div>
        {assetId ? (
          <a className="wb-button" href={listHref}>
            返回资产库
          </a>
        ) : !emptyLibrary && (
          <div className="wb-tool-links">
          <button className="wb-button" onClick={() => setPackageOpen(true)}>导入 Forge 素材包</button>
          <button
            className="wb-button"
            aria-busy={loading}
            disabled={loading}
            onClick={() => {
              updateListing({ offset: 0, snapshot: '' });
              setReload((v) => v + 1);
              setFailedPreviews([]);
            }}
          >
            刷新资产
          </button>
          </div>
        )}
      </div>
      {pending && (
        <dialog className="wb-asset-dialog" ref={(node) => { if (node && !node.open) node.showModal(); }} onCancel={(event) => { event.preventDefault(); if (!managing) setPending(null); }} aria-labelledby="asset-management-title">
          <h2 id="asset-management-title">{pending.operation === 'trash' ? '移入回收站' : '恢复素材'} · {pending.assets.length} 件</h2>
          <p>{pending.operation === 'trash' ? '所选素材将从资产库隐藏，可在回收站恢复。源文件、制作记录和已有场景引用保留，不释放磁盘空间。' : '所选素材将重新出现在资产库。来源离线或文件缺失时，恢复不会修复源文件。'}</p>
          <ul>{pending.assets.map((a) => <li key={a.id}>{a.title}{a.candidateIndex ? ` · 候选 ${a.candidateIndex}` : ''} · {labels[a.kind]}<small>{a.id}</small></li>)}</ul>
          {notice && <output>{notice}</output>}
          <div className="wb-tool-links">
            <button className="wb-button" disabled={managing} onClick={() => setPending(null)}>取消</button>
            <button className="wb-button" disabled={managing} onClick={() => void confirmManagement()}>{managing ? '正在处理…' : pending.operation === 'trash' ? '确认移入回收站' : '确认恢复'}</button>
          </div>
        </dialog>
      )}
      {error && (
        <p role="alert" className="wb-notice">
          {error}
        </p>
      )}
      {notice && (
        <output className="wb-notice wb-block-notice">{notice}</output>
      )}
      {assetId ? (
        asset && !error ? (
          <section>
            <h2>
              {asset.title}
              {asset.candidateIndex ? ` · 候选 ${asset.candidateIndex}` : ''}
            </h2>
            {asset.trashedAt && <p className="wb-notice">已移入回收站 · {new Date(asset.trashedAt).toLocaleString('zh-CN')}</p>}
            {preview(asset)}

            <p>
              {labels[asset.kind]} · {asset.statusLabel}
              {asset.frameCount ? ` · ${asset.frameCount} 帧` : ''}
              {asset.width ? ` · ${asset.width} × ${asset.height}` : ''}
            </p>

            {asset.readiness?.issues.map((message) => (
              <p className="wb-notice" key={message}>
                {message}
              </p>
            ))}
            <div className="wb-tool-links">
              <button className="wb-button" disabled={managing || exporting} onClick={() => { setNotice(''); setPending({ operation: asset.trashedAt ? 'restore' : 'trash', assets: [asset] }); }}>{asset.trashedAt ? '恢复到资产库' : '移入回收站'}</button>
              {!asset.trashedAt && !asset.attachmentOnly && asset.kind === 'character' && purposesFor(asset, ['image']).some((rule) => rule.targets.includes('reference-art')) && <a className="wb-button" href={importLink('reference-art', 'image', asset.id)}>用作角色参考</a>}
              {!asset.trashedAt && asset.availability === 'available' && asset.id.startsWith('image:') && <button className="wb-button" onClick={() => setLocalEditTask(asset.id.slice('image:'.length))}>局部调整图片</button>}
              {asset.kind === 'interactable' && <a className="wb-button" href={importLink('interactable-editor','interactable',asset.id)}>编辑交互物项目</a>}
              {!!purposesFor(asset, ['image']).length && <a className="wb-button" href={importLink('interactable-editor','image',asset.id)}>用于交互物外观</a>}
              {asset.kind === 'animation' && <a className="wb-button" href={importLink('interactable-editor','animation',asset.id)}>用于交互物动画</a>}
              {asset.origin !== 'imported-package' && asset.editorPath && asset.kind !== 'interactable' && (
                <a className="wb-button" href={editorHref(asset.editorPath, asset.id)}>
                  在原工具中打开
                </a>
              )}
              <button
                className="wb-button"
                disabled={exporting}
                onClick={() => void downloadAssets([asset.id])}
              >
                {exporting ? '正在打包…' : '下载素材（ZIP）'}
              </button>
            </div>
            {(asset.origin !== 'imported-package' || asset.readiness?.godotPackageAvailable) && ['interactable','animation'].includes(asset.kind) && asset.revision && <button className="wb-button wb-primary" onClick={()=>offerGodotExport({name:asset.title,assetId:asset.id,revision:asset.revision})}>导出到游戏项目</button>}
            <details className="wb-asset-sources">
              <summary>来源文件与版本</summary>
              <p>创建时间：{asset.createdAt ? new Date(asset.createdAt).toLocaleString() : '未知'}</p>
              <p>版本指纹：{asset.revision}</p>
              {asset.files?.map((f) => (
                <p key={f.key}>
                  <code>{f.path}</code> ·{' '}
                  {f.available ? '已校验' : '缺失'}
                </p>
              ))}
              {!!asset.history?.length && (
                <>
                  <h3>制作与导出记录</h3>
                  {asset.history.map((entry) => (
                    <p key={entry.taskId}>
                      <a href={entry.viewPath}>{operationLabel(entry.operation)} · {new Date(entry.createdAt).toLocaleString()}</a>
                    </p>
                  ))}
                </>
              )}
            </details>
          </section>
        ) : (
          !error && <p>正在读取这件资产…</p>
        )
      ) : (
        emptyLibrary ? (
          <div className="wb-empty-state">
            <p>资产库还没有素材。保存的角色原图、动画和交互物会出现在这里，也可以导入已有的 Forge 素材包。</p>
            <button className="wb-button wb-primary" onClick={() => setPackageOpen(true)}>导入 Forge 素材包</button>
            <button className="wb-text-button" onClick={() => updateListing({ scope: 'trashed', offset: 0, snapshot: '' })}>查看回收站</button>
          </div>
        ) : (
        <>
          <nav className="wb-asset-scope ui-segmented" aria-label="资产范围">
            {(['active', 'trashed'] as const).map((value) => <button key={value} className="wb-button" aria-pressed={scope === value} onClick={() => { updateListing({ scope: value, offset: 0, snapshot: '' }); }}>{value === 'active' ? '已保存素材' : '回收站'}</button>)}
          </nav>
          {scope === 'trashed' && <p className="wb-notice">这里的素材可以恢复。源文件仍保留在原处，不释放磁盘空间。</p>}
          <form
            className="wb-tool-links wb-asset-filters"
            onSubmit={(e) => {
              e.preventDefault();
              updateListing({ query: query.trim(), offset: 0, snapshot: '' });
            }}
          >
            <input
              aria-label="搜索资产"
              className="wb-input"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="搜索角色、动作或作品名称"
            />
            <NativeSelect
              aria-label="资产类型"
              className="wb-select"
              value={kind}
              onChange={(e) => {
                updateListing({ kind: e.target.value, offset: 0, snapshot: '' });
              }}
            >
              <NativeSelectOption value="">全部类型</NativeSelectOption>
              {Object.entries(labels).map(([id, label]) => (
                <NativeSelectOption key={id} value={id}>
                  {label}
                </NativeSelectOption>
              ))}
            </NativeSelect>
            <button className="wb-button" type="submit">
              查找
            </button>
            {!!selected.length && <>
              <button
                className="wb-button"
                type="button"
                disabled={exporting}
                onClick={() => void downloadAssets(selected.map((a) => a.id))}
              >
                {exporting ? '正在打包…' : `下载所选素材（${selected.length}）`}
              </button>
              <button type="button" className="wb-button" disabled={managing || exporting} onClick={() => { setNotice(''); setPending({ operation: scope === 'trashed' ? 'restore' : 'trash', assets: [...selected] }); }}>{scope === 'trashed' ? '恢复所选' : '移入回收站'}（{selected.length}）</button>
              <button type="button" className="wb-button wb-ghost" onClick={() => setSelected([])}>取消选择</button>
            </>}
          </form>
          {catalog && (
            <>
              <p className="wb-muted wb-asset-count" title={catalog.coverage.complete ? catalog.coverage.note : undefined}>
                {catalog.total} 件资产 · 按创建时间排序 · 点击素材查看详情
              </p>
              {!catalog.coverage.complete && <p className="wb-notice">{catalog.coverage.note}</p>}
              {catalog.coverage.issues.map((i, index) => (
                <output key={index}>{i.message}</output>
              ))}
              <div className="wb-asset-grid" data-selecting={selected.length > 0 || undefined}>
                {catalog.assets.map((a) => (
                  <article
                    key={a.id}
                    className="wb-asset-card"
                    data-imported={importedIds.includes(a.id) || undefined}
                  >
                    <a
                      href={assetLocationHref({ ...locationState, asset: a.id })}
                      onClick={rememberScroll}
                      aria-label={`查看 ${a.title}${a.candidateIndex ? ` 候选 ${a.candidateIndex}` : ''}`}
                    >
                      {preview(a)}
                    </a>
                    <label className="wb-asset-select" title="选择素材，用于批量下载或移入回收站">
                      <input
                          type="checkbox"
                          aria-label={`选择 ${a.title}${a.candidateIndex ? ` 候选 ${a.candidateIndex}` : ''}`}
                          checked={selected.some((item) => item.id === a.id)}
                          disabled={
                            exporting ||
                            (!selected.some((item) => item.id === a.id) && selected.length >= 100)
                          }
                          onChange={(e) =>
                            setSelected((ids) =>
                              e.target.checked
                                ? [...ids, a]
                                : ids.filter((item) => item.id !== a.id),
                            )
                          }
                        />
                    </label>
                    <div className="wb-asset-card-foot">
                      <div className="wb-asset-card-copy">
                        <h2>
                          <a href={assetLocationHref({ ...locationState, asset: a.id })} onClick={rememberScroll}>
                            {a.title}{importedIds.includes(a.id) && <small> · 本次导入</small>}
                            {a.candidateIndex ? ` · 候选 ${a.candidateIndex}` : ''}
                          </a>
                        </h2>
                        <p>
                          {labels[a.kind]} ·{' '}
                          {a.availability === 'missing'
                            ? '文件缺失'
                            : a.statusLabel}
                          {a.frameCount ? ` · ${a.frameCount} 帧` : ''}
                        </p>
                      </div>
                      {!a.trashedAt && a.editorPath && <a className="wb-button" href={editorHref(a.editorPath, a.id)} onClick={rememberScroll}>继续编辑</a>}
                    </div>
                  </article>
                ))}
              </div>
              {!catalog.assets.length && (
                <p className="wb-empty-state">
                  {scope === 'trashed' ? '回收站是空的。' : '没有匹配的素材，可以更换搜索条件或类型。'}
                </p>
              )}
              {paged && <div className="wb-tool-links wb-asset-pages">
                <button
                  className="wb-button"
                  disabled={!page.offset}
                  onClick={() =>
                    updateListing({
                      offset: Math.max(0, page.offset - 24),
                      snapshot: catalog.snapshot,
                    })
                  }
                >
                  上一页
                </button>
                <button
                  className="wb-button"
                  disabled={catalog.nextOffset === null}
                  onClick={() =>
                    updateListing({
                      offset: catalog.nextOffset!,
                      snapshot: catalog.snapshot,
                    })
                  }
                >
                  下一页
                </button>
              </div>}
            </>
          )}
          {!catalog && !error && <p>正在读取已保存资产…</p>}
        </>
        )
      )}
      {packageOpen && <AssetPackageImport onClose={closePackages} onImported={(ids) => {
        setImportedIds(ids); updateListing({ query: '', kind: '', scope: 'active', offset: 0, snapshot: '' });
        setReload(value => value + 1);
        setNotice(`已完成素材包导入，共 ${ids.length} 件素材。`);
      }} />}
      {localEditTask && <ImageEditWorkspace target={{ kind: 'image-task', taskId: localEditTask }} initialEditId={editNavigation?.editId} initialCandidateVersion={editNavigation?.candidateVersion} onNavigationChange={writeImageEditNavigation} onClose={() => { setLocalEditTask(null); setEditNavigation(null); clearImageEditNavigation(); }} onAdopt={async receipt => {
        if (!receipt.adoption.assetId) throw new Error('图片变体未返回素材身份。');
        const nextId = receipt.adoption.assetId;
        setLocalEditTask(null); setEditNavigation(null); clearImageEditNavigation(); setAsset(null); setAssetId(nextId); setReload(value => value + 1);
        const url = new URL(location.href); url.searchParams.set('asset', nextId); history.replaceState(null, '', url.pathname + url.search);
        setNotice('局部调整版本已保存为新素材，原图保留。');
      }} />}
    </main>
  );
}
