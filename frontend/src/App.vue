<script setup lang="ts">
import { Toaster } from '@/components/ui/toast'
import GlobalConfirmDialog from '@/components/common/GlobalConfirmDialog.vue'
</script>

<template>
  <RouterView />
  <Toaster />
  <GlobalConfirmDialog />
</template>
