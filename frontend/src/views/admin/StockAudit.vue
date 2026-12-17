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
</template>

<script setup>
import { inject } from 'vue'

const { today, failed, checking, refreshAudit } = inject('stockAudit')
</script>

<style scoped>
.audit-heading { display: flex; align-items: center; justify-content: space-between; }
.el-alert { margin-bottom: 8px; }
p { font-size: 14px; color: #526071; }
</style>
