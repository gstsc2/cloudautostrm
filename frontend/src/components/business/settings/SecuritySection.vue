<script setup lang="ts">
import { computed } from 'vue'
import CredentialsHealthCard from '@/components/business/settings/CredentialsHealthCard.vue'
import { USER_WRITE } from '@/constants/permissions'
import { useAuthStore } from '@/stores/auth'

const auth = useAuthStore()
const canWriteUser = computed(() => auth.permissions.includes(USER_WRITE))
</script>

<template>
  <div class="space-y-6">
    <CredentialsHealthCard :can-write="canWriteUser" />
  </div>
</template>
