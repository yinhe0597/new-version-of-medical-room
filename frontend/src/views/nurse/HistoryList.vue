<template>
  <div class="history-list-container">
    <h2>历史诊疗记录</h2>

    <div class="filter-bar">
      <el-select
        v-model="filterNurseId"
        placeholder="全体护士"
        clearable
        style="width: 160px"
      >
        <el-option label="全体护士" :value="null" />
        <el-option
          v-for="n in nurseOptions"
          :key="n.id"
          :label="n.real_name"
          :value="n.id"
        />
      </el-select>
      <el-select
        v-model="filterDoctorId"
        placeholder="全体医生"
        clearable
        style="width: 160px"
      >
        <el-option label="全体医生" :value="null" />
        <el-option
          v-for="d in doctorOptions"
          :key="d.id"
          :label="d.real_name"
          :value="d.id"
        />
      </el-select>
      <el-date-picker
        v-model="dateRange"
        type="daterange"
        range-separator="至"
        start-placeholder="开始日期"
        end-placeholder="结束日期"
        value-format="YYYY-MM-DD"
        style="width: 280px"
      />
      <el-input
        v-model="searchName"
        placeholder="搜索患者姓名"
        :prefix-icon="Search"
        clearable
        style="width: 200px"
      />
      <el-select v-model="filterStatus" placeholder="全部状态" clearable style="width: 140px">
        <el-option label="全部" value="" />
        <el-option label="待处理" value="pending" />
        <el-option label="已审核" value="nurse_verified" />
        <el-option label="已收款待发药" value="waiting" />
          <el-option label="已完成" value="completed" />
        <el-option label="已驳回" value="rejected" />
        <el-option label="已撤销" value="revoked" />
      </el-select>
      <el-button type="primary" @click="handleSearch">查询</el-button>
    </div>

    <el-table :data="historyList" v-loading="loading" stripe style="width: 100%">
      <el-table-column prop="created_at" label="就诊时间" width="180" />
      <el-table-column prop="patient_name" label="患者姓名" width="120" />
      <el-table-column prop="student_id" label="学号" width="150" />
      <el-table-column prop="doctor_name" label="医生" width="120" />
      <el-table-column prop="diagnosis" label="诊断" min-width="160" show-overflow-tooltip />
      <el-table-column label="费用总额" width="120">
        <template #default="scope">
          ¥{{ scope.row.total_amount.toFixed(2) }}
        </template>
      </el-table-column>
      <el-table-column label="状态" width="100">
        <template #default="scope">
          <el-tag :type="getStatusTagType(scope.row.status)">
            {{ scope.row.delivery_state === 'waiting' ? '待发药' : getStatusText(scope.row.status) }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column label="操作" width="180">
        <template #default="scope">
          <el-button
            v-if="scope.row.status === 'completed'"
            type="primary"
            link
            @click="openDetail(scope.row)"
          >
            编辑处置情况
          </el-button>
          <el-button
            v-else
            type="info"
            link
            @click="openDetail(scope.row)"
          >
            查看详情
          </el-button>
          <el-button
            v-if="scope.row.status === 'completed' && scope.row.payment_id"
            type="success"
            link
            @click="openReceipt(scope.row)"
          >
            打印小票
          </el-button>
        </template>
      </el-table-column>
      <template #empty>暂无历史记录</template>
    </el-table>

    <div class="pagination" v-if="total > 0">
      <el-pagination
        v-model:current-page="currentPage"
        v-model:page-size="pageSize"
        :total="total"
        :page-sizes="[10, 20, 50, 100]"
        layout="total, sizes, prev, pager, next"
        @current-change="handlePageChange"
        @size-change="handleSizeChange"
      />
    </div>

    <!-- 编辑处置对话框 -->
    <el-dialog v-model="showDetail" title="编辑处置情况" width="580px">
      <div v-if="currentRow" class="detail-info">
        <el-descriptions :column="2" border>
          <el-descriptions-item label="患者姓名">{{ currentRow.patient_name }}</el-descriptions-item>
          <el-descriptions-item label="学号">{{ currentRow.student_id }}</el-descriptions-item>
          <el-descriptions-item label="医生姓名">{{ currentRow.doctor_name }}</el-descriptions-item>
          <el-descriptions-item label="就诊时间">{{ currentRow.created_at }}</el-descriptions-item>
          <el-descriptions-item label="诊断" :span="2">{{ currentRow.diagnosis || '无' }}</el-descriptions-item>
          <el-descriptions-item label="费用总额">¥{{ currentRow.total_amount.toFixed(2) }}</el-descriptions-item>
          <el-descriptions-item label="当前状态">
            <el-tag :type="getStatusTagType(currentRow.status)">
              {{ currentRow.delivery_state === 'waiting' ? '待发药' : getStatusText(currentRow.status) }}
            </el-tag>
          </el-descriptions-item>
        </el-descriptions>

        <div v-if="currentRow.delivery_state === 'waiting'">
          <p v-for="item in delivery?.items" :key="item.item_id">
            {{ item.drug_name }} {{ item.specification }} {{ item.batch_no }} × {{ item.quantity }} {{ item.sale_unit }}
          </p>
          <p v-for="(plan, code) in delivery?.stock_plan" :key="code">
            {{ plan.batch_no }} 需新拆 {{ plan.opened_packs }} 件
          </p>
          <el-alert v-if="delivery?.stock_error" :title="delivery.stock_error" type="error" />
          <el-button type="primary" :disabled="!delivery || !!delivery.stock_error" @click="deliver">确认交付并出库</el-button>
        </div>
        <div v-if="currentRow.revoked_at" class="revoke-info">
          <el-alert type="warning" :closable="false" show-icon>
            <template #title>
              <span>撤销时间：{{ currentRow.revoked_at }}</span>
            </template>
            <template #default>
              <span>撤销原因：{{ currentRow.revoke_reason || '-' }}</span>
            </template>
          </el-alert>
        </div>
      </div>

      <template #footer>
        <el-button v-if="currentRow?.delivery_state === 'delivered'" type="warning"
          @click="$router.push({ path: '/nurse/returns', query: { visit: currentRow.visit_id } })">登记退药</el-button>
        <el-button
          v-if="currentRow?.delivery_state === 'waiting'"
          type="danger"
          @click="handleRevoke"
        >
          撤销交易
        </el-button>
        <el-button @click="showDetail = false">关闭</el-button>
      </template>
    </el-dialog>

    <!-- 收费票据对话框 -->
    <el-dialog v-model="showReceipt" title="收费票据" width="400px" center>
      <div v-loading="receiptLoading" class="receipt-preview" id="receipt-print-area">
        <h3 style="text-align: center">校医务室收费凭证</h3>
        <p>时间: {{ receiptRow?.paid_at }}</p>
        <p>单号: {{ receiptRow?.payment_id }}</p>
        <hr/>
        <p>姓名: {{ receiptVisit?.patient?.name }} ({{ receiptVisit?.patient?.student_id }})</p>
        <p>诊断: {{ receiptVisit?.diagnosis || '无' }}</p>

        <div class="prescription-print-info">
          <p><strong>处方明细：</strong></p>
          <div v-for="item in receiptVisit?.items" :key="item.item_id" class="item-line">
            - {{ item.drug_name }} ({{ item.specification }}) x{{ item.quantity }}
              <span v-if="item.split_line">同一医嘱第 {{ item.split_line }} 行分批 · {{ item.batch_no }}，用法不叠加</span>
            <br v-if="item.type === 1" />
            <span v-if="item.type === 1">&nbsp;&nbsp;用法: {{ formatUsageLine(item) }}</span>
          </div>
        </div>

        <div v-if="receiptVisit?.doctor_advice" class="advice-print-info" style="margin-top: 10px; padding: 5px; border: 1px solid #eee;">
          <p><strong>医生小贴士：</strong></p>
          <p>{{ receiptVisit.doctor_advice }}</p>
        </div>

        <div v-if="receiptVisit?.special_note" style="margin-top: 10px; padding: 5px; border: 1px solid #e6a23c; background: #fdf6ec;">
          <p><strong>特殊配药备注：</strong></p>
          <p>{{ receiptVisit.special_note }}</p>
        </div>

        <hr/>
        <p v-if="receiptRow?.payment_original_amount">应收: ¥ {{ receiptRow?.payment_original_amount.toFixed(2) }}</p>
        <p v-if="receiptRow?.payment_original_amount">优惠类型: 职工优惠</p>
        <p>{{ receiptRow?.payment_original_amount ? '实收' : '金额' }}: ¥ {{ (receiptRow?.payment_amount || 0).toFixed(2) }}</p>
        <p>支付方式: {{ getPaymentMethodText(receiptRow?.payment_method) }}</p>
        <hr/>
        <p style="text-align: center">盖章有效</p>
      </div>
      <template #footer>
        <el-button @click="showReceipt = false">关闭</el-button>
        <el-button type="primary" :disabled="receiptLoading || !receiptVisit" @click="printReceipt">打印</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { ref, onMounted } from 'vue'
import request from '@/api/request'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Search } from '@element-plus/icons-vue'
import { printElement, RECEIPT_PRINT_STYLES } from '@/utils/print'

const loading = ref(false)
const historyList = ref([])
const searchName = ref('')
const filterStatus = ref('')
const filterNurseId = ref(null)
const filterDoctorId = ref(null)
const dateRange = ref(null)
const nurseOptions = ref([])
const doctorOptions = ref([])
const showDetail = ref(false)
const currentRow = ref(null)

// 分页
const currentPage = ref(1)
const pageSize = ref(20)
const total = ref(0)

// 票据相关
const showReceipt = ref(false)
const receiptLoading = ref(false)
const receiptRow = ref(null)
const receiptVisit = ref(null)

const getStatusText = (status) => {
  const map = {
    pending: '待处理',
    nurse_verified: '已审核',
    completed: '已完成',
    rejected: '已驳回',
    revoked: '已撤销'
  }
  return map[status] || status
}

const getStatusTagType = (status) => {
  const map = {
    pending: 'warning',
    nurse_verified: '',
    completed: 'success',
    rejected: 'danger',
    revoked: 'info'
  }
  return map[status] ?? 'info'
}

const fetchStaffList = async () => {
  try {
    const res = await request.get('/nurse/staff-list')
    const { doctors, nurses } = res.data || {}
    doctorOptions.value = doctors || []
    nurseOptions.value = nurses || []
  } catch (error) {
    console.error('获取医护人员列表失败', error)
  }
}

let historyRequest = 0
const fetchHistory = async () => {
  const requestId = ++historyRequest
  loading.value = true
  try {
    const params = {
      page: currentPage.value,
      size: pageSize.value
    }
    if (filterNurseId.value != null) params.nurse_id = filterNurseId.value
    if (filterDoctorId.value != null) params.doctor_id = filterDoctorId.value
    if (dateRange.value) {
      params.date_from = dateRange.value[0]
      params.date_to = dateRange.value[1]
    }
    if (searchName.value) {
      params.search_name = searchName.value.trim()
    }
    if (filterStatus.value) {
      params.status = filterStatus.value
    }
    const res = await request.get('/nurse/my-history', { params })
    if (requestId !== historyRequest) return
    historyList.value = res.data || []
    total.value = res.meta ? res.meta.total : 0
  } catch (error) {
    if (requestId !== historyRequest) return
    ElMessage.error(error.msg || '获取历史记录失败')
  } finally {
    if (requestId === historyRequest) loading.value = false
  }
}

const handleSearch = () => {
  currentPage.value = 1
  fetchHistory()
}

const handlePageChange = (val) => {
  currentPage.value = val
  fetchHistory()
}

const handleSizeChange = (val) => {
  pageSize.value = val
  currentPage.value = 1
  fetchHistory()
}

const delivery = ref(null)
const deliver = async () => {
  const row = currentRow.value
  try {
    await ElMessageBox.confirm('已核对 ' + row.patient_name + ' 的批次和实发数量？', '确认发药')
    await request.post('/nurse/visits/' + row.visit_id + '/deliver')
    showDetail.value = false
    await fetchHistory()
  } catch (error) {
    if (!['cancel', 'close'].includes(error)) ElMessage.error(error.msg || '发药失败，请刷新')
  }
}

const openDetail = async (row) => {
  delivery.value = null
  currentRow.value = row
  showDetail.value = true
  if (row.delivery_state === 'waiting') {
    try {
      const res = await request.get('/nurse/visits/' + row.visit_id)
      if (currentRow.value?.visit_id === row.visit_id && res.data.delivery_state === 'waiting') delivery.value = res.data
    } catch {
      ElMessage.error('无法获取发药明细')
    }
  }
}

let receiptRequest = 0
const openReceipt = async (row) => {
  const requestId = ++receiptRequest
  receiptVisit.value = null
  receiptRow.value = row
  receiptLoading.value = true
  showReceipt.value = true
  try {
    const res = await request.get(`/nurse/visits/${row.visit_id}`)
    if (requestId !== receiptRequest || !showReceipt.value) return
    if (res.data.receipt_snapshot) {
      // 优先使用执行时保存的小票快照（即使药品已删除也能正常显示）
      const s = res.data.receipt_snapshot
      receiptVisit.value = {
        patient: { name: s.patient_name, student_id: s.patient_student_id },
        diagnosis: s.diagnosis,
        doctor_advice: s.doctor_advice,
        special_note: s.special_note,
        items: s.items,
      }
    } else {
      receiptVisit.value = res.data
    }
  } catch (error) {
    if (requestId !== receiptRequest || !showReceipt.value) return
    ElMessage.error(error.msg || '获取处方详情失败')
    showReceipt.value = false
  } finally {
    if (requestId === receiptRequest) receiptLoading.value = false
  }
}

const printReceipt = async () => {
  if (!showReceipt.value || receiptLoading.value || !receiptVisit.value) return
  const printArea = document.getElementById('receipt-print-area')
  if (!printArea) return
  if (!printElement(printArea, { title: '收费凭证', styles: RECEIPT_PRINT_STYLES })) {
    ElMessage.warning('请允许弹出窗口以完成打印')
    return
  }
  showReceipt.value = false
  const pid = receiptRow.value?.payment_id
  if (pid) {
    try {
      await request.put(`/nurse/payments/${pid}/print`)
    } catch (error) {
      console.error(error)
      ElMessage.warning(error.msg || '已打开打印窗口，但未能记录打印状态')
    }
  }
}

const getPaymentMethodText = (val) => {
  const map = { 'cash': '现金', 'card': '一卡通', 'other': '其他' }
  return map[val] || val
}

const safeText = (val) => {
  const s = String(val == null ? '' : val).trim()
  if (!s) return '-'
  if (s.includes('?')) return '-'
  return s
}

const formatUsageLine = (row) => {
  if (!row) return '-'
  if (row.is_intravenous) {
    const parts = [`配伍${row.infusion_group || '?'}`]
    if (row.infusion_dosage_value) parts.push(`${row.infusion_dosage_value}${row.infusion_dosage_unit || ''}`)
    if (row.infusion_method) parts.push(row.infusion_method)
    return parts.join(' / ')
  }
  return `${safeText(row.usage)} / ${safeText(row.dosage)} / ${safeText(row.frequency)} / ${safeText(row.timing)}`
}

const handleRevoke = async () => {
  const visitId = currentRow.value.visit_id
  try {
    const { value } = await ElMessageBox.prompt(
      '仅限尚未发药的整单。原交易将标记为已撤销，请先确认款项已退回，撤销仅释放预留。请填写原因。',
      '撤销交易确认', {
        confirmButtonText: '确认撤销',
        cancelButtonText: '取消',
        inputValidator: val => Boolean(val?.trim()) || '撤销原因不能为空'
      }
    )
    await request.post(`/nurse/visits/${visitId}/revoke`, {
      reason: value.trim()
    })
    ElMessage.success('交易已成功撤销')
    showDetail.value = false
    await fetchHistory()
  } catch (error) {
    if (!['cancel', 'close'].includes(error)) ElMessage.error(error.msg || '撤销失败')
  }
}

onMounted(() => {
  fetchStaffList()
  fetchHistory()
})
</script>

<style scoped>
.history-list-container {
  padding: 20px;
}
.filter-bar {
  display: flex;
  gap: 12px;
  margin-bottom: 16px;
}
.pagination {
  margin-top: 16px;
  display: flex;
  justify-content: flex-end;
}
.detail-info {
  margin-bottom: 10px;
}
.revoke-info {
  margin-top: 16px;
}
.receipt-preview {
  line-height: 1.6;
}
.receipt-preview p {
  margin: 4px 0;
}
.receipt-preview .item-line {
  margin: 2px 0 2px 10px;
}
.advice-print-info {
  font-size: 13px;
}
</style>
