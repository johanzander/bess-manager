import { describe, it, expect, vi, beforeEach } from 'vitest'
import api from '../../lib/api'
import { fetchDashboardData, replanNow } from '../scheduleApi'

const deferred = () => {
  let resolve!: (value: unknown) => void
  let reject!: (reason: unknown) => void
  const promise = new Promise((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

beforeEach(() => {
  vi.restoreAllMocks()
})

// The dashboard widgets each poll on their own; #981 saw four identical
// requests per refresh.
describe('fetchDashboardData', () => {
  it('shares one request between identical concurrent callers', async () => {
    const pending = deferred()
    const get = vi.spyOn(api, 'get').mockReturnValue(pending.promise as never)

    const calls = Array.from({ length: 4 }, () => fetchDashboardData(undefined, 'quarter-hourly'))
    pending.resolve({ data: { date: 'today' } })

    expect(await Promise.all(calls)).toEqual(Array(4).fill({ date: 'today' }))
    expect(get).toHaveBeenCalledTimes(1)
  })

  it('keeps requests for another date or resolution separate', async () => {
    const get = vi.spyOn(api, 'get').mockResolvedValue({ data: {} } as never)

    await Promise.all([
      fetchDashboardData(undefined, 'quarter-hourly'),
      fetchDashboardData(undefined, 'hourly'),
      fetchDashboardData('2026-12-01', 'quarter-hourly'),
    ])

    expect(get).toHaveBeenCalledTimes(3)
  })

  it('fetches again once the previous request has finished', async () => {
    const get = vi.spyOn(api, 'get').mockResolvedValue({ data: {} } as never)

    await fetchDashboardData()
    await fetchDashboardData()

    expect(get).toHaveBeenCalledTimes(2)
  })

  it('fetches again after a failed request', async () => {
    const get = vi
      .spyOn(api, 'get')
      .mockRejectedValueOnce(new Error('down'))
      .mockResolvedValueOnce({ data: { ok: true } } as never)

    await expect(fetchDashboardData()).rejects.toThrow('down')
    await expect(fetchDashboardData()).resolves.toEqual({ ok: true })
    expect(get).toHaveBeenCalledTimes(2)
  })

  it('does not wait on a stalled request: a later poll sends its own', async () => {
    vi.useFakeTimers()
    try {
      const stalled = deferred()
      const get = vi
        .spyOn(api, 'get')
        .mockReturnValueOnce(stalled.promise as never)
        .mockResolvedValueOnce({ data: { ok: true } } as never)

      const first = fetchDashboardData()
      vi.advanceTimersByTime(60_000)

      await expect(fetchDashboardData()).resolves.toEqual({ ok: true })
      expect(get).toHaveBeenCalledTimes(2)
      stalled.resolve({ data: {} })
      await first
    } finally {
      vi.useRealTimers()
    }
  })

  it('a stalled request that ends late does not drop the newer one', async () => {
    vi.useFakeTimers()
    try {
      const stalled = deferred()
      const newer = deferred()
      const get = vi
        .spyOn(api, 'get')
        .mockReturnValueOnce(stalled.promise as never)
        .mockReturnValueOnce(newer.promise as never)

      const first = fetchDashboardData()
      vi.advanceTimersByTime(60_000)
      const second = fetchDashboardData()
      stalled.resolve({ data: {} })
      await first
      const third = fetchDashboardData()
      newer.resolve({ data: { ok: true } })

      expect(await Promise.all([second, third])).toEqual([{ ok: true }, { ok: true }])
      expect(get).toHaveBeenCalledTimes(2)
    } finally {
      vi.useRealTimers()
    }
  })
})

describe('replanNow', () => {
  it('stops later callers sharing a request that predates the new plan', async () => {
    const beforeReplan = deferred()
    vi.spyOn(api, 'post').mockResolvedValue({ data: { success: true } } as never)
    vi.spyOn(api, 'get')
      .mockReturnValueOnce(beforeReplan.promise as never)
      .mockResolvedValueOnce({ data: { plan: 'new' } } as never)

    const early = fetchDashboardData()
    await replanNow()

    expect(await fetchDashboardData()).toEqual({ plan: 'new' })
    beforeReplan.resolve({ data: { plan: 'old' } })
    await early
  })
})
