<template>
  <el-card v-if="role === 'nurse' && visitId" class="entry">
    <h3>原处方 #{{ visitId }} · 登记患者退药</h3>
    <el-alert type="warning" :closable="false" title="请核对原单和实物批号。退回物品单独隔离，不增加可售库存。诊查费和治疗费不在此退回。" />
    <el-table :data="lines">
      <el-table-column prop="name" label="品名" />
      <el-table-column prop="specification" label="规格" />
      <el-table-column prop="batch" label="批次" />
      <el-table-column prop="issued" label="已发" />
      <el-table-column prop="returned" label="已登记" />
      <el-table-column label="本次退回" width="175">
        <template #default="{ row }">
          <el-input-number v-model="row.quantity" :min="0" :max="row.issued - row.returned" :precision="0" />
        </template>
      </el-table-column>
    </el-table>
    <el-input v-model="reason" maxlength="200" placeholder="退药原因及隔离存放位置" />
    <el-button @click="lines.forEach(x => x.quantity = x.issued - x.returned)">退回全部剩余物品</el-button>
    <el-button type="primary" :disabled="!reason.trim() || !selection.length" @click="register">登记隔离</el-button>
  </el-card>
  <el-card>
    <h3>退药隔离台账</h3>
    <el-table :data="rows" stripe>
      <el-table-column prop="id" label="退药单" width="86" />
      <el-table-column prop="visit_id" label="原处方" width="86" />
      <el-table-column prop="registered_at" label="登记时间" width="155" />
      <el-table-column label="隔离物品" min-width="220">
        <template #default="{ row }">
          <div v-for="x in row.items" :key="x.item_id">{{ x.name }} {{ x.specification }} · {{ x.batch }} × {{ x.quantity }}（¥{{ money(x.cents) }}）</div>
        </template>
      </el-table-column>
      <el-table-column label="原因 / 复核意见" min-width="155">
        <template #default="{ row }">{{ row.reason }}<div>{{ row.note }}</div></template>
      </el-table-column>
      <el-table-column label="应退金额">
        <template #default="{ row }">¥{{ money(row.amount_cents) }}</template>
      </el-table-column>
      <el-table-column label="状态" width="122">
        <template #default="{ row }">{{ labels[row.state] }}</template>
      </el-table-column>
      <el-table-column label="操作" width="165">
        <template #default="{ row }">
          <template v-if="role === 'admin' && ['held', 'isolated'].includes(row.state)">
            <el-button link type="primary" @click="review(row, true)">复核通过</el-button>
            <el-button link @click="review(row, false)">暂缓</el-button>
          </template>
        </template>
      </el-table-column>
    </el-table>
    <el-pagination v-model:current-page="page" :page-size="30" :total="total" layout="prev, pager, next" @current-change="load" />
  </el-card>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import request from '@/api/request'
import { useUserStore } from '@/store/user'

const role = useUserStore().userInfo.role
const visitId = Number(useRoute().query.visit)
const lines = ref([])
const rows = ref([])
const page = ref(1)
const total = ref(0)
const reason = ref('')
const selection = computed(() => lines.value.filter(x => x.quantity > 0))
const money = cents => (cents / 100).toFixed(2)
const labels = { isolated: '已隔离待复核', held: '暂缓 · 仍隔离', approved: '待退款确认' }

const load = async () => {
  const { data } = await request.get('/returns', { params: { page: page.value } })
  rows.value = data.rows
  total.value = data.total
  if (role === 'nurse' && visitId) {
    const res = await request.get('/nurse/returns/' + visitId + '/items')
    lines.value = res.data.map(x => ({ ...x, quantity: 0 }))
  }
}
const report = err => {
  if (!['cancel', 'close'].includes(err)) ElMessage.error(err.msg || '操作失败，请刷新核对')
}
const register = async () => {
  try {
    const items = selection.value.map(({ item_id, quantity, returned }) => ({ item_id, quantity, returned }))
    await ElMessageBox.confirm('已核对处方 #' + visitId + ' 并将退回实物单独隔离？', '登记退药')
    const res = await request.post('/nurse/returns', { visit_id: visitId, items, reason: reason.value })
    ElMessage.success('已登记退药单 #' + res.data.id + '，待管理员复核')
    reason.value = ''
    page.value = 1
    await load()
  } catch (err) { report(err) }
}
const review = async (row, approve) => {
  try {
    const { value } = await ElMessageBox.prompt('请填写复核意见，物品继续隔离', (approve ? '通过' : '暂缓') + '退药单 #' + row.id)
    await request.post('/admin/returns/' + row.id + '/review', { approve, note: value })
    await load()
  } catch (err) { report(err) }
}
onMounted(() => load().catch(report))
</script>

<style scoped>
.entry, .el-input { margin-bottom: 16px; }
.el-input, .el-pagination { margin-top: 16px; }
</style>
