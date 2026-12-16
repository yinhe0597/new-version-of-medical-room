import { expect, it } from 'vitest'
import { itemAmount, saleOptions } from './saleOptions'

it('does not synthesize a second price from legacy flags', () => {
  const rows = saleOptions([{ id: 7, type: 1, has_scattered: true, scattered_price: 1, stock: 2, price: 10 }])
  expect(rows).toHaveLength(1)
  expect(rows[0]).toMatchObject({ display_price: 10, maxStock: 2, is_scattered: false })
})

it('uses the selected portion size, batch, effective stock and eligibility in all pickers', () => {
  const data = [{ id: 9, type: 1, variant_type: 'retail', specification: '2片', price: 2.5,
    stock: 10, batch_no: 'B1', stock_error: '有效期待核实' }, { id: 8, type: 2 }]
  expect(saleOptions(data, true)).toHaveLength(1)
  expect(saleOptions(data)[0]).toMatchObject({ display_price: 2.5, maxStock: 10, out_of_stock: true })
  expect(saleOptions(data)[0].option_label).toContain('2片/份 · B1')
})

it('prices confirmed portions by batch instead of applying the selected price to all portions', () => {
  expect(itemAmount({ price: 1.2, quantity: 14 })).toBe(16.8)
  expect(itemAmount({ price: 1.2, quantity: 14, batches: [
    { price: 1.4, quantity: 10 }, { price: 1.2, quantity: 4 }
  ] })).toBe(18.8)
})
