/**
 * 环境变量工具
 *
 * 用于在前端配置后端 API/WS 地址
 */

function normalizeBase(input: string): string {
  return input.replace(/\/+$/, "");
}

export function isTailnetCockpit(): boolean {
  return (
    typeof document !== 'undefined' &&
    document.querySelector('meta[name="jiuwen-app-mode"]')?.getAttribute('content') === 'tailnet-cockpit'
  );
}

export function getApiBase(): string {
  if (isTailnetCockpit()) return '';
  const desktopApiBase = typeof window !== 'undefined' ? window.jiuwenDesktop?.apiBase : undefined;
  if (desktopApiBase) return normalizeBase(desktopApiBase);
  const raw = import.meta.env.VITE_API_BASE as string | undefined;
  if (!raw) return "";
  return normalizeBase(raw);
}

export function getWsBase(): string {
  const desktopWsBase = typeof window !== 'undefined' ? window.jiuwenDesktop?.wsBase : undefined;
  if (desktopWsBase) return normalizeBase(desktopWsBase);
  const raw = import.meta.env.VITE_WS_BASE as string | undefined;
  if (raw) return normalizeBase(raw);
  const apiBase = getApiBase();
  if (!apiBase) return "";
  return apiBase.replace(/^http:/, "ws:").replace(/^https:/, "wss:");
}
