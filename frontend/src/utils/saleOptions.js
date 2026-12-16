// A sale option always points to one real price and inventory row.
export function saleOptions(rows, infusion = false) {
  return rows.filter(d => !infusion || d.type === 1).map(d => {
    const kind = d.variant_type === 'retail' ? '散售 ' + d.specification + '/份'
      : d.variant_type === 'pack' ? '整装/' + d.unit
        : d.type === 2 ? '项目' : d.type === 3 ? '耗材' : d.unit || '独立库存'
    const label = [kind, d.batch_no, d.expiry_date, d.stock_error].filter(Boolean).join(' · ')
    return {
      ...d, option_id: String(d.id), option_label: label,
      display_price: d.price, is_scattered: false,
      maxStock: d.type === 2 ? 999 : d.stock,
      out_of_stock: Boolean(d.out_of_stock || d.stock_error)
    }
  })
}

export const itemAmount = row => row.batches
  ? row.batches.reduce((total, part) => total + Math.round(part.price * 100) * part.quantity, 0) / 100
  : Math.round(row.price * row.quantity * 100) / 100
