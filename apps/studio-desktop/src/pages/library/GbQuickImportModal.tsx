/** GameBanana Quick Fetch + Local Browser Download + Auto-Enrich modal for the Mod Library. */
import { useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { Spinner } from '@fluentui/react-components';
import { CloseIcon, DownloadIcon, FolderIcon } from '../../components/Icons';
import { StatusPill } from '../../components/StudioPrimitives';
import type { EcosystemId } from '../../ecosystems/types';
import { call, onNotification } from '../../rpc/client';
import type { GbBrowserJob, GbParsedFileItem, GbParsedModDetail } from '../../rpc/schema';

interface Props {
  ecosystem: EcosystemId;
  onClose: () => void;
  onCompleted?: () => void;
}

function fmtSize(bytes: number): string {
  if (!bytes || bytes <= 0) return '—';
  if (bytes >= 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  return `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

export function GbQuickImportModal({ ecosystem, onClose, onCompleted }: Props) {
  const { t } = useTranslation();
  const [inputUrl, setInputUrl] = useState('');
  const [fetching, setFetching] = useState(false);
  const [error, setError] = useState('');
  const [detail, setDetail] = useState<GbParsedModDetail | null>(null);
  const [shotIdx, setShotIdx] = useState(0);
  const [selectedFileId, setSelectedFileId] = useState<number>(0);
  const [downloader, setDownloader] = useState<string>('browser');
  const [targetEco, setTargetEco] = useState<string>(ecosystem);
  const [watchDir, setWatchDir] = useState<string>('');
  const [downloadGallery, setDownloadGallery] = useState(true);
  const [overwriteCover, setOverwriteCover] = useState(true);
  const [showDesc, setShowDesc] = useState(false);
  const [activeJob, setActiveJob] = useState<GbBrowserJob | null>(null);
  const [starting, setStarting] = useState(false);

  useEffect(() => {
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === 'Escape') {
        onClose();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);

  useEffect(() => {
    const unsub = onNotification('gb.browserDownload.progress', (payload) => {
      const job = payload as GbBrowserJob | null;
      if (!job || !job.id) return;
      setActiveJob((prev) => {
        if (!prev || prev.id !== job.id) return prev;
        if (job.status === 'done' && prev.status !== 'done') {
          onCompleted?.();
        }
        return job;
      });
    });
    return unsub;
  }, [onCompleted]);

  // Fallback polling while a browser download job is running
  useEffect(() => {
    if (
      !activeJob ||
      !['starting', 'waiting_browser', 'downloading', 'deploying', 'enriching'].includes(activeJob.status)
    ) {
      return;
    }
    const timer = window.setInterval(() => {
      void call('gb.browserDownload.status', { id: activeJob.id })
        .then((res) => {
          if (res?.job) {
            setActiveJob(res.job);
            if (res.job.status === 'done') {
              onCompleted?.();
            }
          }
        })
        .catch(() => undefined);
    }, 1500);
    return () => window.clearInterval(timer);
  }, [activeJob, onCompleted]);

  async function handleFetch() {
    const raw = inputUrl.trim();
    if (!raw) {
      setError('请粘贴 GameBanana 模组链接或纯数字 ID');
      return;
    }
    setFetching(true);
    setError('');
    setActiveJob(null);
    try {
      const res = await call('gb.parseAndFetch', { url: raw });
      setDetail(res);
      setShotIdx(0);
      setSelectedFileId(res.files?.[0]?.id ?? 0);
      if (res.defaultDownloadDir && !watchDir) {
        setWatchDir(res.defaultDownloadDir);
      }
      if (res.downloaders?.length) {
        setDownloader(res.downloaders[0].id);
      }
    } catch (err) {
      setError(String(err));
    } finally {
      setFetching(false);
    }
  }

  const selectedFile: GbParsedFileItem | undefined =
    detail?.files.find((f) => f.id === selectedFileId) ?? detail?.files[0];

  async function handleStartDownload() {
    if (!detail || !selectedFile) return;
    setStarting(true);
    setError('');
    try {
      const res = await call('gb.browserDownload.start', {
        mod: detail,
        file: selectedFile,
        targetEcosystem: targetEco,
        downloader,
        watchDir,
        downloadGallery,
        overwriteCover,
      });
      setActiveJob(res.job);
    } catch (err) {
      setError(String(err));
    } finally {
      setStarting(false);
    }
  }

  async function handlePickWatchDir() {
    try {
      const picked = await call('app.pickDirectory', { title: '选择浏览器下载监听目录' });
      if (picked?.path) {
        setWatchDir(picked.path);
      }
    } catch {
      // ignore if cancelled
    }
  }

  async function handleAttachLocalFile() {
    if (!activeJob) return;
    try {
      const picked = await call('app.pickFile', {
        title: '选择浏览器已下载好的 Mod 压缩包',
        filter: 'Mod archives (*.zip;*.7z;*.rar;*.bem)|*.zip;*.7z;*.rar;*.bem|All files (*.*)|*.*',
      });
      if (!picked?.path) return;
      const res = await call('gb.browserDownload.attachFile', {
        id: activeJob.id,
        path: picked.path,
      });
      if (res?.job) setActiveJob(res.job);
    } catch (err) {
      setError(String(err));
    }
  }

  async function handleCancelJob() {
    if (!activeJob) return;
    await call('gb.browserDownload.cancel', { id: activeJob.id }).catch(() => undefined);
    setActiveJob((prev) => (prev ? { ...prev, status: 'cancelled', message: '已取消' } : prev));
  }

  const activeShot = detail?.screenshots?.[shotIdx] ?? detail?.screenshots?.[0];
  const isJobRunning =
    Boolean(activeJob) &&
    ['starting', 'waiting_browser', 'downloading', 'deploying', 'enriching'].includes(
      activeJob!.status,
    );

  const modal = (
    <div
      className="mod-detail-overlay"
      role="dialog"
      aria-modal="true"
      aria-label="GameBanana 一键抓取与本机浏览器下载"
      onClick={(ev) => {
        if (ev.target === ev.currentTarget && !starting) {
          onClose();
        }
      }}
    >
      <div className="mod-detail-modal gb-quick-modal">
        <header className="mod-detail-header">
          <div className="mod-detail-header-title">
            <h2>{t('library.gbQuick.title', 'GameBanana 一键下载与元信息填装')}</h2>
            <div className="mod-detail-header-pills">
              <StatusPill tone="accent">本机浏览器下载</StatusPill>
              <StatusPill tone="neutral">自动填图集 / 网址 / 快捷键</StatusPill>
            </div>
          </div>
          <div className="mod-detail-header-right">
            <button
              type="button"
              className="lib-head-icon-btn"
              aria-label={t('common.close', '关闭')}
              onClick={onClose}
            >
              <CloseIcon size={14} />
            </button>
          </div>
        </header>

        <div className="gb-quick-searchbar">
          <input
            type="text"
            className="mod-detail-input"
            placeholder="粘贴 GameBanana 模组链接或 ID（例如 https://gamebanana.com/mods/649781 或 649781）"
            value={inputUrl}
            disabled={fetching}
            onChange={(e) => setInputUrl(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                e.preventDefault();
                void handleFetch();
              }
            }}
          />
          <button
            type="button"
            className="lib-head-btn is-primary"
            disabled={fetching || !inputUrl.trim()}
            onClick={() => void handleFetch()}
          >
            {fetching ? <Spinner size="extra-tiny" /> : null}
            <span>{fetching ? '正在抓取…' : '一键解析'}</span>
          </button>
        </div>

        {error ? (
          <div role="alert" className="mod-detail-banner is-err" style={{ margin: '0 20px 10px' }}>
            {error}
          </div>
        ) : null}

        <div className="gb-quick-content">
          {!detail ? (
            <div className="gb-quick-empty">
              <DownloadIcon size={28} />
              <strong>粘贴任意 GameBanana 模组链接，一步完成下载与入库</strong>
              <p>
                自动解析官网全量预览图、作者与原发布页链接、正文内中英文快捷键清单；
                点击下载后自动拉起你的本机浏览器下载，落盘即自动导入并把图片、网址与快捷键全部填好。
              </p>
            </div>
          ) : (
            <div className="gb-quick-grid">
              {/* Left column: Official screenshots + gallery strip + metadata */}
              <div className="gb-quick-left">
                <div className="gb-quick-hero">
                  {activeShot ? (
                    <img src={activeShot.url} alt={detail.name} className="gb-quick-hero-img" />
                  ) : (
                    <div className="mod-detail-cover-empty">
                      <FolderIcon size={24} />
                      <span>无官网预览图</span>
                    </div>
                  )}
                  {detail.screenshots.length > 1 ? (
                    <span className="gb-gallery-counter">
                      {shotIdx + 1} / {detail.screenshots.length}
                    </span>
                  ) : null}
                </div>

                {detail.screenshots.length > 1 ? (
                  <div className="gb-gallery-strip">
                    {detail.screenshots.slice(0, 12).map((shot, idx) => (
                      <button
                        key={shot.url}
                        type="button"
                        className={`gb-gallery-thumb ${idx === shotIdx ? 'is-active' : ''}`}
                        onClick={() => setShotIdx(idx)}
                      >
                        <img src={shot.thumb || shot.url} alt="" loading="lazy" />
                      </button>
                    ))}
                  </div>
                ) : null}

                <div className="gb-quick-meta-card">
                  <div className="gb-quick-mod-name" title={detail.name}>
                    {detail.name}
                  </div>
                  <div className="gb-quick-meta-line">
                    <span>作者：{detail.author || '未知'}</span>
                    {detail.subCategory ? <span>分类：{detail.subCategory}</span> : null}
                    {detail.version ? <span>版本：{detail.version}</span> : null}
                  </div>
                  <div className="gb-quick-meta-line">
                    <button
                      type="button"
                      className="mod-detail-inline-link"
                      onClick={() => window.open(detail.url, '_blank', 'noopener,noreferrer')}
                    >
                      {detail.url} ↗
                    </button>
                  </div>
                </div>

                {/* Extracted Hotkeys Card */}
                <div className="gb-hotkeys-box">
                  <div className="gb-hotkeys-head">
                    <strong>已识别官网快捷键（{detail.hotkeys.length}）</strong>
                    <button
                      type="button"
                      className="mod-detail-inline-link"
                      onClick={() => setShowDesc((v) => !v)}
                    >
                      {showDesc ? '收起说明原文' : '查看说明原文'}
                    </button>
                  </div>
                  {detail.hotkeys.length > 0 ? (
                    <ul className="gb-hotkeys-list">
                      {detail.hotkeys.map((hk, i) => (
                        <li key={`${hk.key}-${i}`}>
                          <kbd className="gb-hotkey-kbd">{hk.key}</kbd>
                          <span className="gb-hotkey-act">{hk.action}</span>
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <div className="gb-hotkeys-empty">
                      发布页正文中未提取到明确快捷键（仍会保存完整原文说明与官网图片）。
                    </div>
                  )}
                  {showDesc ? (
                    <pre className="gb-desc-pre">{detail.descriptionText || '（无正文）'}</pre>
                  ) : null}
                </div>
              </div>

              {/* Right column: File picker + Downloader options + Live status */}
              <div className="gb-quick-right">
                <div className="gb-quick-section">
                  <div className="gb-quick-sec-title">1. 选择要下载的压缩包（{detail.files.length}）</div>
                  <div className="gb-file-list">
                    {detail.files.map((f) => (
                      <label
                        key={f.id}
                        className={`gb-file-opt ${selectedFile?.id === f.id ? 'is-selected' : ''}`}
                      >
                        <input
                          type="radio"
                          name="gb-file"
                          checked={selectedFile?.id === f.id}
                          onChange={() => setSelectedFileId(f.id)}
                        />
                        <div className="gb-file-opt-body">
                          <div className="gb-file-opt-name">{f.file}</div>
                          <div className="gb-file-opt-sub">
                            <span>{fmtSize(f.size)}</span>
                            {f.version ? <span>v{f.version}</span> : null}
                            {f.downloads ? <span>↓ {f.downloads}</span> : null}
                            {f.avResult === 'clean' ? <span className="is-clean">扫描通过</span> : null}
                            {f.archived ? <span>旧版归档</span> : null}
                          </div>
                          {f.description ? (
                            <div className="gb-file-opt-desc">{f.description}</div>
                          ) : null}
                        </div>
                      </label>
                    ))}
                  </div>
                </div>

                <div className="gb-quick-section">
                  <div className="gb-quick-sec-title">2. 下载方式与自动填装设置</div>
                  <div className="gb-quick-opts">
                    <label className="mod-detail-field">
                      <span className="mod-detail-field-label">下载引擎</span>
                      <select
                        className="mod-detail-input"
                        value={downloader}
                        disabled={isJobRunning}
                        onChange={(e) => setDownloader(e.target.value)}
                      >
                        {(detail.downloaders || []).map((d) => (
                          <option key={d.id} value={d.id}>
                            {d.name}
                          </option>
                        ))}
                      </select>
                    </label>

                    <label className="mod-detail-field">
                      <span className="mod-detail-field-label">导入目标生态</span>
                      <select
                        className="mod-detail-input"
                        value={targetEco}
                        disabled={isJobRunning}
                        onChange={(e) => setTargetEco(e.target.value)}
                      >
                        <option value="eff">EFF（EFF 原生包直接导入 / EFMI 包自动送入转换队列）</option>
                        <option value="efmi">EFMI（原样导入 EFMI 模组库）</option>
                        <option value="bem">BEM（直接导入或纯 Python 转为 BEM）</option>
                      </select>
                    </label>

                    {downloader === 'browser' ? (
                      <label className="mod-detail-field">
                        <span className="mod-detail-field-label">浏览器下载监听目录</span>
                        <div className="mod-detail-input-row">
                          <input
                            type="text"
                            className="mod-detail-input"
                            value={watchDir}
                            disabled={isJobRunning}
                            onChange={(e) => setWatchDir(e.target.value)}
                          />
                          <button
                            type="button"
                            className="lib-head-btn"
                            disabled={isJobRunning}
                            onClick={() => void handlePickWatchDir()}
                          >
                            选择
                          </button>
                        </div>
                      </label>
                    ) : null}

                    <div className="gb-quick-checks">
                      <label>
                        <input
                          type="checkbox"
                          checked={downloadGallery}
                          disabled={isJobRunning}
                          onChange={(e) => setDownloadGallery(e.target.checked)}
                        />
                        <span>下载官网全部预览图（最多 12 张）到模组图集</span>
                      </label>
                      <label>
                        <input
                          type="checkbox"
                          checked={overwriteCover}
                          disabled={isJobRunning}
                          onChange={(e) => setOverwriteCover(e.target.checked)}
                        />
                        <span>将官网首图自动设为 Mod 封面（preview.jpg）</span>
                      </label>
                    </div>
                  </div>
                </div>

                {activeJob ? (
                  <div className={`gb-job-card is-${activeJob.status}`}>
                    <div className="gb-job-top">
                      <strong>
                        {activeJob.status === 'done'
                          ? '✅ 全部完成'
                          : activeJob.status === 'error'
                            ? '❌ 执行失败'
                            : activeJob.status === 'cancelled'
                              ? '已取消'
                              : '正在处理…'}
                      </strong>
                      <span className="lib-tabular">{activeJob.file}</span>
                    </div>
                    <div className="gb-job-msg">{activeJob.message}</div>
                    {activeJob.status === 'waiting_browser' ? (
                      <div className="gb-job-actions">
                        <button
                          type="button"
                          className="lib-head-btn"
                          onClick={() => void handleAttachLocalFile()}
                        >
                          浏览器存到别处了？手动选中文件立即导入
                        </button>
                        <button
                          type="button"
                          className="lib-head-btn lib-head-btn-danger"
                          onClick={() => void handleCancelJob()}
                        >
                          取消等待
                        </button>
                      </div>
                    ) : null}
                    {activeJob.status === 'done' ? (
                      <div className="gb-job-summary">
                        <span>图集：{activeJob.galleryCount} 张</span>
                        <span>快捷键：{activeJob.hotkeyCount} 条</span>
                        {activeJob.queuedIds.length > 0 ? (
                          <span>已入转换队列：{activeJob.queuedIds.length} 项</span>
                        ) : null}
                      </div>
                    ) : null}
                  </div>
                ) : null}
              </div>
            </div>
          )}
        </div>

        <footer className="mod-detail-footer">
          <span className="mod-detail-muted">
            下载落盘后自动写入 _gb_meta/、preview.jpg、快捷键与来源说明.txt 及 Studio 元数据账本
          </span>
          <div className="mod-detail-footer-actions">
            <button type="button" className="lib-head-btn" onClick={onClose}>
              关闭
            </button>
            {detail && selectedFile ? (
              <button
                type="button"
                className="lib-head-btn is-primary"
                disabled={starting || isJobRunning}
                onClick={() => void handleStartDownload()}
              >
                <DownloadIcon size={13} />
                <span>
                  {downloader === 'browser'
                    ? '唤起本机浏览器下载并自动填装'
                    : downloader === 'idm'
                      ? '调用 IDM 下载并自动填装'
                      : '开始下载并自动填装'}
                </span>
              </button>
            ) : null}
          </div>
        </footer>
      </div>
    </div>
  );

  return typeof document !== 'undefined' ? createPortal(modal, document.body) : modal;
}
