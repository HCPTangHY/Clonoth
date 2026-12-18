import { isInstance } from './instance';

export interface Server {
  origin: string;
  name: string;
  running?: boolean;
  windows?: { id: string; title: string }[];
}

// Validate the raw input before URL can normalize a path or credentials away.
export function serverAddress(input: string, httpsOnly = false): string {
  const text = input.trim();
  if (!/^https?:\/\/[^\s/?#@\\]+\/?$/i.test(text)) throw new Error('请填写完整的服务器地址，不含账号、路径、参数或片段。');
  let url: URL;
  try { url = new URL(text); } catch { throw new Error('请检查服务器地址和端口。'); }
  if (httpsOnly && url.protocol !== 'https:') throw new Error('Android 客户端仅支持 HTTPS 服务器。');
  if (url.protocol !== 'https:' && !['127.0.0.1', '[::1]'].includes(url.hostname)) {
    throw new Error('远程服务器需要 HTTPS。本机可使用 http://127.0.0.1 加端口。');
  }
  if ((/^cln\d+-/.test(url.hostname) || url.hostname.endsWith('.invalid')) && !isInstance(url.origin)) {
    throw new Error('Clonoth 连接地址无效，请重新复制完整地址。');
  }
  return url.origin;
}
