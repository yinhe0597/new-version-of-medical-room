import { beforeEach, expect, it, vi } from 'vitest'
import request from '@/api/request'
import PrescriptionHistory from './PrescriptionHistory.vue'

vi.mock('@/api/request', () => ({ default: { get: vi.fn(), put: vi.fn() } }))
vi.mock('vue-router', () => ({ useRouter: () => ({}) }))
vi.mock('element-plus', () => ({ ElMessage: { success: vi.fn(), error: vi.fn() } }))
vi.mock('vue', async (original) => ({ ...await original(), onMounted: vi.fn(), useSSRContext: () => ({}) }))

let page
beforeEach(() => {
  vi.resetAllMocks()
  page = PrescriptionHistory.setup({}, { expose() {} })
})

it('saves only the latest selected visit when edit responses arrive out of order', async () => {
  const first = Promise.withResolvers()
  request.get.mockReturnValueOnce(first.promise)
    .mockResolvedValueOnce({ data: { chief_complaint: 'B' } })
    .mockResolvedValueOnce({ data: [], meta: { total: 0 } })
  const pending = page.openSupplementDialog({ id: 1 })
  await page.openSupplementDialog({ id: 2 })
  first.resolve({ data: { chief_complaint: 'A' } })
  await pending
  await page.submitSupplement()
  expect(request.put).toHaveBeenCalledWith('/doctor/visits/2/medical-record', { chief_complaint: 'B' })
})

it('ignores stale review details after closing and opening another visit', async () => {
  const first = Promise.withResolvers()
  request.get.mockReturnValueOnce(first.promise)
    .mockResolvedValueOnce({ data: { id: 2 } })
    .mockResolvedValue({ data: ['B'] })
  const pending = page.openCaseReview(1)
  page.dialogVisible.value = false
  await page.openCaseReview(2)
  first.resolve({ data: { id: 1 } })
  await pending
  expect(page.visitDetail.value.id).toBe(2)
  expect(request.get).not.toHaveBeenCalledWith('/doctor/visits/1/revisions')
})

it('does not mix revisions from a closed visit with the current review', async () => {
  const old = Promise.withResolvers()
  request.get.mockResolvedValueOnce({ data: { id: 1 } }).mockReturnValueOnce(old.promise)
    .mockResolvedValueOnce({ data: { id: 2 } }).mockResolvedValueOnce({ data: ['B'] })
  await page.openCaseReview(1)
  page.dialogVisible.value = false
  await page.openCaseReview(2)
  old.resolve({ data: ['A'] })
  await old.promise
  expect(page.revisions.value).toEqual(['B'])
})

it('keeps the latest date filter results when an older page arrives late', async () => {
  const old = Promise.withResolvers()
  request.get.mockReturnValueOnce(old.promise).mockResolvedValueOnce({ data: [{ id: 2 }], meta: { total: 1 } })
  const pending = page.fetchHistory()
  page.startDate.value = '2026-07-10'
  await page.fetchHistory()
  old.resolve({ data: [{ id: 1 }], meta: { total: 50 } })
  await pending
  expect(page.historyList.value).toEqual([{ id: 2 }])
  expect(page.total.value).toBe(1)
})
