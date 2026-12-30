/**
 * Build a URL into the `studiofs` custom protocol.
 *
 * This is the ONLY place studiofs URLs may be constructed, because the URL
 * form depends on the webview engine: WebView2 on Windows (and Android) maps a
 * custom scheme onto an http origin (`http://studiofs.localhost`), while
 * WebKitGTK on Linux and WKWebView on macOS address the scheme directly
 * (`studiofs://localhost`). Hardcoding either form anywhere else breaks the
 * other platform silently.
 *
 * Each relative-path segment is percent-encoded individually; slashes
 * between segments are preserved.
 */
const WINDOWS_WEBVIEW =
  typeof navigator !== 'undefined' && /Windows/i.test(navigator.userAgent);

function isWebBridgeRuntime(): boolean {
  return (
    typeof window !== 'undefined' &&
    !('__TAURI_INTERNALS__' in window) &&
    Boolean((window as unknown as { __STUDIO_WEB_BRIDGE__?: boolean }).__STUDIO_WEB_BRIDGE__)
  );
}

export function studioFileUrl(rootId: string, relativePath: string): string {
  const segments = relativePath
    .split(/[\\/]+/)
    .filter((segment) => segment.length > 0)
    .map(encodeURIComponent)
    .join('/');
  if (isWebBridgeRuntime()) {
    return `${window.location.origin}/studiofs/${encodeURIComponent(rootId)}/${segments}`;
  }
  const origin = WINDOWS_WEBVIEW ? 'http://studiofs.localhost' : 'studiofs://localhost';
  return `${origin}/${encodeURIComponent(rootId)}/${segments}`;
}
