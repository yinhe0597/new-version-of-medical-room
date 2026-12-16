<template>
  <el-checkbox v-model="onlyOpen" @change="page = 1; load()">只看未还清</el-checkbox>
  <el-table :data="rows" stripe>
    <el-table-column prop="id" label="单号" width="72" />
    <el-table-column prop="created_at" label="登记时间" width="156" />
    <el-table-column label="品名 / 批次" min-width="175">
      <template #default="{ row }">{{ row.name }} · {{ row.specification }}<br>{{ row.batch }}</template>
    </el-table-column>
    <el-table-column label="科室 / 经办人">
      <template #default="{ row }">{{ row.department }} · {{ row.recipient }}</template>
    </el-table-column>
    <el-table-column label="用途">
      <template #default="{ row }">{{ row.kind === 'loan' ? '借用' : '领用' }}</template>
    </el-table-column>
    <el-table-column prop="quantity" label="出库" />
    <el-table-column prop="returned" label="已还" />
    <el-table-column prop="consumed" label="已领用" />
    <el-table-column prop="remaining" label="待还" />
    <el-table-column prop="cost" label="领用成本(元)" width="115" />
    <el-table-column label="操作" width="145">
      <template #default="{ row }">
        <template v-if="row.remaining">
          <el-button link type="primary" @click="open(row, 'return')">归还</el-button>
          <el-button link type="warning" @click="open(row, 'consume')">转领用</el-button>
        </template>
      </template>
    </el-table-column>
  </el-table>
  <el-pagination v-model:current-page="page" layout="total, prev, pager, next" :total="total" :page-size="30" @current-change="load" />
  <el-dialog v-model="visible" title="院内借用与领用" width="470px" append-to-body>
    <p>{{ target.name }} · {{ target.specification }} · {{ target.batch_no || target.batch }}</p>
    <el-form label-width="100px">
      <template v-if="!action">
        <el-form-item label="用途">
          <el-radio-group v-model="form.kind"><el-radio label="loan">临时借用</el-radio><el-radio label="issue">直接领用</el-radio></el-radio-group>
        </el-form-item>
        <el-form-item label="科室"><el-input v-model.trim="form.department" maxlength="80" /></el-form-item>
        <el-form-item label="经办人"><el-input v-model.trim="form.recipient" maxlength="80" /></el-form-item>
      </template>
      <el-form-item :label="action === 'return' ? '归还数量' : action ? '转领用数量' : '出库数量'">
        <el-input-number v-model="form.quantity" :min="1" :max="action ? target.remaining : target.available_stock" :precision="0" />
      </el-form-item>
      <el-checkbox v-if="action === 'return'" v-model="form.checked">已核对原批、效期及质量，整装仍原封，允许回库</el-checkbox>
      <el-alert v-if="action === 'consume'" type="warning" :closable="false" title="转领用只核销借出余额，不再扣库存。" />
    </el-form>
    <template #footer>
      <el-button @click="visible = false">取消</el-button>
      <el-button type="primary" :loading="saving" :disabled="action === 'return' && !form.checked" @click="save">确认登记</el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { ref } from 'vue'
import { ElMessage } from 'element-plus'
import request from '@/api/request'

const emit = defineEmits(['updated'])
const rows = ref([])
const total = ref(0)
const page = ref(1)
const onlyOpen = ref(false)
const visible = ref(false)
const saving = ref(false)
const action = ref('')
const form = ref({})
const target = ref({})
const path = '/nurse/internal-issues'

const load = async () => {
  try {
    const { data } = await request.get(path, { params: { page: page.value, open: Number(onlyOpen.value) } })
    rows.value = data.rows
    total.value = data.total
  } catch (err) { ElMessage.error(err.msg || '读取内部登记失败') }
}
const open = (row, mode = '') => {
  action.value = mode
  target.value = row
  form.value = { quantity: 1, department: '', recipient: '', kind: 'loan', checked: false }
  visible.value = true
}
const save = async () => {
  saving.value = true
  try {
    const row = target.value
    if (action.value) {
      await request.post(path + '/' + row.id, { ...form.value, action: action.value, remaining: row.remaining })
    } else {
      await request.post(path, { ...form.value, drug_id: row.id, version: row.version })
    }
    visible.value = false
    ElMessage.success('已登记')
    emit('updated')
    await load()
  } catch (err) {
    ElMessage.error(err.msg || '登记失败，请刷新后核对')
  } finally {
    saving.value = false
  }
}
defineExpose({ open, load })
</script>
