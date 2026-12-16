import axios from 'axios'

export const http = axios.create({
  baseURL: '',
  timeout: 30_000,
})

/**
 * 从 FastAPI 错误响应里取出可读消息。
 *
 * 后端有两类 detail：
 * - 字符串：`HTTPException(400, '商品不存在')`
 * - 对象：测试连接之类返回结构化结果 `{success, message, latency_ms}`
 *   旧版 Flask 把 message 放在响应体的 `msg` 字段（前端读 res.msg 显示），
 *   新版如果只认字符串会把整个原因丢掉，界面只剩一个 400。
 */
function extractMessage(data: unknown, fallback: string): string {
  const body = data as { detail?: unknown; msg?: string; message?: string } | undefined
  const detail = body?.detail

  if (typeof detail === 'string' && detail) return detail
  if (body?.msg) return body.msg
  if (body?.message) return body.message

  if (detail && typeof detail === 'object') {
    const nested = detail as { message?: unknown; msg?: unknown }
    if (typeof nested.message === 'string' && nested.message) return nested.message
    if (typeof nested.msg === 'string' && nested.msg) return nested.msg
    // 兜底：把对象序列化出来，总比只显示 "400" 有用
    try {
      return JSON.stringify(detail)
    } catch {
      return fallback
    }
  }
  return fallback
}

export interface HttpError extends Error {
  /** FastAPI 原始 detail（字符串或结构化对象）。 */
  detail?: unknown
  status?: number
  checks?: unknown
  missingIds?: number[]
  missingSkus?: string[]
  extraIds?: number[]
  groupId?: string
  groupIds?: string[]
  [key: string]: unknown
}

/**
 * 构造前端统一 HTTP 错误：保留可读 message，并把结构化 detail 的字段
 * （checks / missingIds / syncOnlyIds / groupId 等）挂到 Error 上，供预检/批量入口直接展示。
 */
export function buildHttpError(data: unknown, fallback: string, status?: number): HttpError {
  const error = new Error(extractMessage(data, fallback)) as HttpError
  if (status !== undefined) error.status = status
  const detail = (data as { detail?: unknown } | undefined)?.detail
  if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
    error.detail = detail
    for (const [key, value] of Object.entries(detail as Record<string, unknown>)) {
      if (key === 'message' || key === 'msg' || key === 'name' || key === 'stack' || key === 'detail') continue
      error[key] = value
    }
  }
  return error
}

http.interceptors.response.use(
  (response) => response,
  (error) => {
    const data = error.response?.data
    const fallback = error.message || '请求失败'
    return Promise.reject(buildHttpError(data, fallback, error.response?.status))
  },
)

export { extractMessage }
