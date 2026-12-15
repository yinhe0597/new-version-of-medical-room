import { beforeEach, describe, expect, it, vi } from 'vitest'
import request from '@/api/request'
import DrugManagement from './admin/DrugManagement.vue'
import DrugPriceView from './finance/DrugPriceView.vue'

vi.mock('@/api/request', () => ({ default: { get: vi.fn() } }))
vi.mock('@/store/user', () => ({ useUserStore: () => ({}) }))
vi.mock('element-plus', () => ({ ElMessage: { error: vi.fn() }, ElMessageBox: {} }))
vi.mock('vue', async (original) => ({ ...await original(), onMounted: vi.fn(), useSSRContext: () => ({}) }))

describe.each([['admin', DrugManagement], ['finance', DrugPriceView]])('%s drug search', (_, component) => {
  let view
  beforeEach(() => {
    vi.resetAllMocks()
    view = component.setup({}, { expose() {} })
  })

  it('resets pagination when the query changes or clears, but retains it for the same query', async () => {
    request.get.mockResolvedValue({ data: [], meta: { total: 80 } })
    view.page.value = 3
    view.keyword.value = '5%'
    await view.fetchDrugs()
    expect(request.get.mock.calls[0][1].params.page).toBe(1)
    view.page.value = 2
    await view.fetchDrugs()
    expect(request.get.mock.calls[1][1].params.page).toBe(2)
    view.keyword.value = ''
    await view.fetchDrugs()
    expect(view.page.value).toBe(1)
  })

  it('keeps rows and count from the latest query', async () => {
    const old = Promise.withResolvers()
    request.get.mockReturnValueOnce(old.promise).mockResolvedValueOnce({ data: [{ id: 2 }], meta: { total: 1 } })
    const pending = view.fetchDrugs()
    view.keyword.value = '5%'
    await view.fetchDrugs()
    old.resolve({ data: [{ id: 1 }], meta: { total: 80 } })
    await pending
    expect(view.drugList.value).toEqual([{ id: 2 }])
    expect(view.total.value).toBe(1)
  })
})
