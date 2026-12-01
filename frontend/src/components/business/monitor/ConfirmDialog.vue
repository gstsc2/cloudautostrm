<script setup lang="ts">
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import type { ConfirmState } from '@/composables/useConfirm'

defineProps<{ state: ConfirmState }>()

const emit = defineEmits<{
  accept: []
  cancel: []
}>()
</script>

<template>
  <AlertDialog :open="state.open" @update:open="(value: boolean) => { if (!value) emit('cancel') }">
    <AlertDialogContent>
      <AlertDialogHeader>
        <AlertDialogTitle>{{ state.title }}</AlertDialogTitle>
        <AlertDialogDescription v-if="state.description">{{ state.description }}</AlertDialogDescription>
      </AlertDialogHeader>
      <AlertDialogFooter>
        <AlertDialogCancel @click="emit('cancel')">取消</AlertDialogCancel>
        <Button :variant="state.tone === 'danger' ? 'destructive' : 'default'" @click="emit('accept')">
          {{ state.confirmText }}
        </Button>
      </AlertDialogFooter>
    </AlertDialogContent>
  </AlertDialog>
</template>
