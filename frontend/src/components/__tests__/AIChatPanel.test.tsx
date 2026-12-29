import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, act } from '@testing-library/react'

vi.mock('../../lib/api', () => ({
  default: { get: vi.fn(), post: vi.fn(), defaults: { baseURL: '' } },
}))

import api from '../../lib/api'
import AIChatPanel from '../AIChatPanel'

const mockGet = vi.mocked(api.get)

beforeEach(() => {
  vi.useFakeTimers()
  vi.clearAllMocks()
  vi.spyOn(console, 'error').mockImplementation(() => {})
})

afterEach(() => {
  vi.useRealTimers()
})

describe('AIChatPanel', () => {
  it('shows the AI button once the status check succeeds after a failed first attempt (#979)', async () => {
    mockGet
      .mockRejectedValueOnce(new Error('Network Error'))
      .mockResolvedValue({ data: { configured: true, enabled: true, model: 'm' } })

    render(<AIChatPanel />)
    await act(async () => {})
    expect(screen.queryByTitle('Open AI Analyst')).toBeNull()

    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000)
    })

    expect(screen.getByTitle('Open AI Analyst')).toBeTruthy()
    expect(mockGet).toHaveBeenCalledTimes(2)
  })

  it('stays hidden without re-checking when the backend says AI is not configured', async () => {
    mockGet.mockResolvedValue({ data: { configured: false, enabled: true, model: 'm' } })

    render(<AIChatPanel />)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(90_000)
    })

    expect(screen.queryByTitle('Open AI Analyst')).toBeNull()
    expect(mockGet).toHaveBeenCalledTimes(1)
  })
})
