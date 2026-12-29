import { describe, it, expect, vi, beforeEach } from 'vitest'
import api from '../../lib/api'
import { fetchDashboardData } from '../scheduleApi'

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
})
