import { createRouter, createWebHistory } from 'vue-router'
import Login from '@/views/Login.vue'
import { safeJsonParse } from '@/utils/storage'

const resolveHomeByRole = role => {
  if (role === 'doctor') return '/doctor'
  if (role === 'nurse') return '/nurse'
  if (role === 'admin') return '/admin'
  if (role === 'finance') return '/finance'
  return null
}

const routes = [
  {
    path: '/login',
    name: 'Login',
    component: Login
  },
  {
    path: '/',
    redirect: '/login'
  },
  {
    path: '/doctor',
    name: 'DoctorDashboard',
    component: () => import('@/views/doctor/Dashboard.vue'),
    meta: { role: 'doctor' },
    redirect: '/doctor/patient',
    children: [
      {
        path: 'patient',
        name: 'PatientSearch',
        component: () => import('@/views/doctor/PatientSearch.vue')
      },
      {
        path: 'templates/present-illness',
        name: 'PresentIllnessTemplates',
        component: () => import('@/views/doctor/TextTemplates.vue'),
        meta: { templateCategory: 'present_illness', templateTitle: '现病史模板' }
      },
      {
        path: 'templates/physical-exam',
        name: 'PhysicalExamTemplates',
        component: () => import('@/views/doctor/TextTemplates.vue'),
        meta: { templateCategory: 'physical_exam', templateTitle: '体格检查模板' }
      },
      {
        path: 'templates/doctor-advice',
        name: 'DoctorAdviceTemplates',
        component: () => import('@/views/doctor/TextTemplates.vue'),
        meta: { templateCategory: 'doctor_advice', templateTitle: '医生贴士模板' }
      },
      {
        path: 'direct-purchase',
        name: 'DirectPurchase',
        component: () => import('@/views/doctor/DirectPurchase.vue')
      },
      {
        path: 'visit',
        name: 'VisitForm',
        component: () => import('@/views/doctor/VisitForm.vue')
      },
      {
        path: 'history',
        name: 'PrescriptionHistory',
        component: () => import('@/views/doctor/PrescriptionHistory.vue')
      },
      {
        path: 'account-settings',
        name: 'DoctorAccountSettings',
        component: () => import('@/views/AccountSettings.vue')
      }
    ]
  },
  {
    path: '/nurse',
    name: 'NurseDashboard',
    component: () => import('@/views/nurse/Dashboard.vue'),
    meta: { role: 'nurse' },
    redirect: '/nurse/pending',
    children: [
      {
        path: 'pending',
        name: 'PendingList',
        component: () => import('@/views/nurse/PendingList.vue')
      },
      {
        path: 'execute/:visitId',
        name: 'ExecutePrescription',
        component: () => import('@/views/nurse/ExecutePrescription.vue')
      },
      {
        path: 'history',
        name: 'NurseHistory',
        component: () => import('@/views/nurse/HistoryList.vue')
      },
      {
        path: 'inventory',
        name: 'Inventory',
        component: () => import('@/views/nurse/Inventory.vue')
      },
      {
        path: 'drugs',
        name: 'NurseDrugManagement',
        component: () => import('@/views/nurse/DrugManagement.vue')
      },
      {
        path: 'returns',
        component: () => import('@/views/PatientReturns.vue')
      },
      {
        path: 'statistics',
        name: 'NurseStatistics',
        component: () => import('@/views/nurse/Statistics.vue')
      },
      {
        path: 'drug-outbound-report',
        name: 'NurseDrugOutboundReport',
        component: () => import('@/views/nurse/DrugOutboundReport.vue')
      },
      {
        path: 'account-settings',
        name: 'NurseAccountSettings',
        component: () => import('@/views/AccountSettings.vue')
      }
    ]
  },
  {
    path: '/admin',
    name: 'AdminDashboard',
    component: () => import('@/views/admin/Dashboard.vue'),
    meta: { role: 'admin' },
    redirect: '/admin/drugs',
    children: [
      {
        path: 'users',
        name: 'UserManagement',
        component: () => import('@/views/admin/UserManagement.vue')
      },
      {
        path: 'drugs',
        name: 'DrugManagement',
        component: () => import('@/views/admin/DrugManagement.vue')
      },
      {
        path: 'patients',
        name: 'PatientManagement',
        component: () => import('@/views/admin/PatientManagement.vue')
      },
      {
        path: 'returns',
        component: () => import('@/views/PatientReturns.vue')
      },
      {
        path: 'statistics',
        name: 'Statistics',
        component: () => import('@/views/admin/Statistics.vue')
      },
      {
        path: 'drug-outbound-report',
        name: 'AdminDrugOutboundReport',
        component: () => import('@/views/admin/DrugOutboundReport.vue')
      },
      {
        path: 'finance-dashboard',
        name: 'AdminFinanceDashboard',
        component: () => import('@/views/finance/FinanceDashboard.vue')
      },
      {
        path: 'stock-audit',
        component: () => import('@/views/admin/StockAudit.vue'),
        meta: { title: '库存审计' }
      },
      {
        path: 'operation-log',
        name: 'OperationLog',
        component: () => import('@/views/admin/OperationLog.vue'),
        meta: { title: '运营日志' }
      },
      {
        path: 'settings',
        name: 'SystemSettings',
        component: () => import('@/views/admin/SystemSettings.vue')
      }
    ]
  },
  {
    path: '/finance',
    name: 'FinanceDashboard',
    component: () => import('@/views/finance/Dashboard.vue'),
    meta: { role: 'finance' },
    redirect: '/finance/dashboard',
    children: [
      {
        path: 'dashboard',
        name: 'FinanceHome',
        component: () => import('@/views/finance/FinanceDashboard.vue')
      },
      {
        path: 'returns',
        component: () => import('@/views/PatientReturns.vue')
      },
      {
        path: 'statistics',
        name: 'FinanceStatistics',
        component: () => import('@/views/admin/Statistics.vue')
      },
      {
        path: 'drug-outbound-report',
        name: 'FinanceDrugOutboundReport',
        component: () => import('@/views/admin/DrugOutboundReport.vue')
      },
      {
        path: 'drugs',
        name: 'FinanceDrugPriceView',
        component: () => import('@/views/finance/DrugPriceView.vue')
      },
      {
        path: 'account-settings',
        name: 'FinanceAccountSettings',
        component: () => import('@/views/AccountSettings.vue')
      }
    ]
  }
]

const router = createRouter({
  history: createWebHistory(),
  routes
})

router.beforeEach(to => {
  const token = localStorage.getItem('token')
  const user = safeJsonParse(localStorage.getItem('user')) || {}

  if (to.path === '/login') {
    if (token) {
      const target = resolveHomeByRole(user.role)
      if (target) return target
    }
    return true
  }

  if (!token) return '/login'
  if (to.meta.role && to.meta.role !== user.role) return '/login'

  return true
})

export default router
