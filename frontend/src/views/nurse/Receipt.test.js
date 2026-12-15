import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import request from '@/api/request'
import { printElement } from '@/utils/print'
import HistoryList from './HistoryList.vue'
import ExecutePrescription from './ExecutePrescription.vue'

vi.mock('@/api/request', () => ({ default: { get: vi.fn(), put: vi.fn() } }))
vi.mock('@/utils/print', () => ({ printElement: vi.fn(), RECEIPT_PRINT_STYLES: '' }))
vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }), useRoute: () => ({ params: { visitId: 1 } }) }))
vi.mock('element-plus', () => ({ ElMessage: { warning: vi.fn(), error: vi.fn() }, ElMessageBox: {} }))
vi.mock('vue', async (original) => ({ ...await original(), onMounted: vi.fn(), useSSRContext: () => ({}) }))

let history
beforeEach(() => {
  vi.resetAllMocks()
  history = HistoryList.setup({}, { expose() {} })
  vi.stubGlobal('document', { getElementById: () => ({}) })
})
afterEach(() => vi.unstubAllGlobals())

it('keeps the latest receipt snapshot paired with its payment', async () => {
  const old = Promise.withResolvers()
  request.get.mockReturnValueOnce(old.promise)
    .mockResolvedValueOnce({ data: { receipt_snapshot: { patient_name: 'B' } } })
  const pending = history.openReceipt({ visit_id: 1, payment_id: 11 })
  history.showReceipt.value = false
  await history.openReceipt({ visit_id: 2, payment_id: 22 })
  old.resolve({ data: { patient: { name: 'A' } } })
  await pending
  expect(history.receiptVisit.value.patient.name).toBe('B')
  printElement.mockReturnValue(true)
  await history.printReceipt()
  expect(request.put).toHaveBeenCalledWith('/nurse/payments/22/print')
})

it('cannot print while the next receipt is loading', async () => {
  const next = Promise.withResolvers()
  request.get.mockResolvedValueOnce({ data: { patient: { name: 'A' } } }).mockReturnValueOnce(next.promise)
  await history.openReceipt({ visit_id: 1, payment_id: 11 })
  history.showReceipt.value = false
  const pending = history.openReceipt({ visit_id: 2, payment_id: 22 })
  await history.printReceipt()
  next.resolve({ data: { patient: { name: 'B' } } })
  await pending
  expect(printElement).not.toHaveBeenCalled()
  expect(request.put).not.toHaveBeenCalled()
})

it('does not mark a blocked reprint as printed', async () => {
  request.get.mockResolvedValueOnce({ data: { patient: { name: 'A' } } })
  await history.openReceipt({ visit_id: 1, payment_id: 11 })
  printElement.mockReturnValue(false)
  await history.printReceipt()
  expect(printElement).toHaveBeenCalledOnce()
  expect(request.put).not.toHaveBeenCalled()
  expect(history.showReceipt.value).toBe(true)
})

it('marks the checkout receipt only after the popup opens', async () => {
  const checkout = ExecutePrescription.setup({}, { expose() {} })
  checkout.receiptData.value = { payment_id: 11 }
  checkout.showReceipt.value = true
  printElement.mockReturnValueOnce(false).mockReturnValueOnce(true)
  await checkout.printReceipt()
  expect(request.put).not.toHaveBeenCalled()
  await checkout.printReceipt()
  expect(request.put).toHaveBeenCalledExactlyOnceWith('/nurse/payments/11/print')
})

it('does not finish loading or replace results when an older patient search resolves', async () => {
  const old = Promise.withResolvers()
  const current = Promise.withResolvers()
  request.get.mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise)
  const pending = history.fetchHistory()
  history.searchName.value = 'B'
  const latest = history.fetchHistory()
  old.resolve({ data: [{ visit_id: 1 }], meta: { total: 10 } })
  await pending
  expect(history.loading.value).toBe(true)
  expect(history.historyList.value).toEqual([])
  current.resolve({ data: [{ visit_id: 2 }], meta: { total: 1 } })
  await latest
  expect(history.historyList.value).toEqual([{ visit_id: 2 }])
  expect(history.total.value).toBe(1)
  expect(history.loading.value).toBe(false)
})
