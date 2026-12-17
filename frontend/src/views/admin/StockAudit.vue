<template>
  <el-card>
    <template #header>
      <div class="audit-heading">
        <strong>库存审计 · 今日预警</strong>
        <el-button :loading="checking" @click="refreshAudit">立即核验</el-button>
      </div>
    </template>
    <el-alert v-if="failed" title="核验失败，请重试。当前状态未知。" type="error" :closable="false" />
    <template v-else-if="today">
      <p>{{ today.day }}　签名通过 {{ today.verified }} 条　无签名 {{ today.unsigned }} 条　每分钟刷新</p>
      <el-alert v-if="!today.alerts.length" title="今日暂未检出异常" type="success" :closable="false" />
      <el-alert v-for="item in today.alerts" :key="item.code + item.message"
                :type="['modified', 'deleted'].includes(item.code) ? 'error' : 'warning'"
                :title="item.message" :closable="false" />
      <p>盘亏或同一人当日撤销收费达到 3 笔时提醒复核。预警不会冻结库存。</p>
      <router-link to="/admin/operation-log">查看运营日志</router-link>
    </template>
  </el-card>
  <el-card class="daily" v-loading="loading">
    <template #header>
      <div class="audit-heading">
        <strong>每日库存差异报告</strong>
        <el-date-picker v-model="day" type="date" value-format="YYYY-MM-DD" :clearable="false"
                        :disabled="loading" @change="loadDaily" />
        <el-button @click="loadDaily">查询</el-button>
        <el-button type="primary" :disabled="!daily?.available" @click="download">导出 Excel</el-button>
      </div>
    </template>
    <el-alert v-if="error" type="error" :title="error" :closable="false" />
    <el-empty v-else-if="daily && !daily.available" description="该日暂无归档，请检查日期或调度状态" />
    <template v-else-if="daily">
      <el-alert v-if="daily.changed" type="error" title="当前数据与归档不一致，请复核。原日报保持不变。" :closable="false" />
      <template v-if="daily.changed && daily.review">
        <el-alert v-if="daily.review.logs_changed" title="运营日志内容或核验结果已变化" type="warning" :closable="false" />
        <p v-for="alert in daily.review.integrity_alerts" :key="alert.message">当前核验 · {{ alert.message }}</p>
        <el-table v-if="daily.review.stock_changes.length" :data="daily.review.stock_changes" max-height="300" border>
          <el-table-column prop="drug_name" label="变动项目" min-width="140" />
          <el-table-column prop="batch_no" label="批号" min-width="110" />
          <el-table-column prop="message" label="归档值 → 当前值" min-width="310" />
        </el-table>
      </template>
      <p>归档于 {{ daily.created_at }}　签名通过　共 {{ daily.rows.length }} 项　差异 {{ daily.differences }} 项　缺快照 {{ daily.unverified }} 项</p>
      <el-collapse v-if="daily.alerts.length">
        <el-collapse-item :title="'当日操作预警（' + daily.alerts.length + '）'">
          <div v-for="item in daily.alerts" :key="item.message">{{ item.message }}</div>
        </el-collapse-item>
      </el-collapse>
      <p>应存 = 期初 + 入库 − 出库 + 调整。差异 = 期末 − 应存。缺少任一边界快照时只展示回算数量。</p>
      <el-switch v-model="exceptionsOnly" active-text="只看差异和缺快照" />
      <el-table :data="rows" max-height="450" stripe empty-text="没有符合条件的项目">
        <el-table-column prop="drug_name" label="药品或耗材" min-width="145" />
        <el-table-column prop="batch_no" label="批号" min-width="100" />
        <el-table-column prop="unit" label="单位" width="68" />
        <el-table-column v-for="(label, key) in columns" :key="key" :prop="key" :label="label" align="right" />
        <el-table-column label="差异" width="100" align="right">
          <template #default="{ row }">
            <el-tag v-if="row.difference === null" type="warning">缺快照</el-tag>
            <el-tag v-else-if="row.difference" type="danger">{{ row.difference }}</el-tag>
            <span v-else>0</span>
          </template>
        </el-table-column>
      </el-table>
    </template>
  </el-card>
</template>

<script setup>
import { computed, inject, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import request from '@/api/request'

const { today, failed, checking, refreshAudit } = inject('stockAudit')
const columns = { opening_stock: '期初', inbound: '入库', outbound: '出库', adjustment: '调整', expected: '应存', closing_stock: '期末' }
const daily = ref(null)
const loading = ref(false)
const error = ref('')
const day = ref('')
const exceptionsOnly = ref(true)
const rows = computed(() => (daily.value?.rows || []).filter(row => !exceptionsOnly.value || row.difference !== 0))

const loadDaily = async () => {
  if (loading.value) return
  loading.value = true
  daily.value = null
  error.value = ''
  try {
    const params = day.value ? { day: day.value } : {}
    daily.value = (await request.get('/admin/stock-audit/daily', { params })).data
    day.value = daily.value.day
  } catch (err) {
    error.value = err.msg || '日报查询失败，请重试'
  } finally {
    loading.value = false
  }
}
const download = async () => {
  const selected = daily.value.day
  try {
    const blob = await request.get('/admin/stock-audit/daily/export', { params: { day: selected }, responseType: 'blob' })
    const link = document.createElement('a')
    link.href = URL.createObjectURL(blob)
    link.download = `库存差异-${selected}.xlsx`
    link.click()
    setTimeout(() => URL.revokeObjectURL(link.href), 1000)
  } catch (err) {
    ElMessage.error(err.msg || '导出失败，请重新核验')
  }
}
onMounted(loadDaily)
</script>

<style scoped>
.daily { margin-top: 18px; }
.audit-heading strong { margin-right: auto; }
.audit-heading { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; justify-content: space-between; }
.el-alert { margin-bottom: 8px; }
p { font-size: 14px; color: #526071; }
</style>
