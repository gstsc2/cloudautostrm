import { useQuery } from '@tanstack/vue-query'
import { fetchTasks, fetchTaskSchedulerSetting, fetchMagicRegex } from '@/api/tasks'
import { parseServerDate } from '@/lib/datetime'

export function useTasksQuery(enabled: () => boolean = () => true, followInitialRun = false) {
  return useQuery({
    queryKey: ['tasks'],
    queryFn: () => fetchTasks(),
    enabled,
    refetchInterval: (query) => {
      if (!followInitialRun) return false
      const now = Date.now()
      const pending = query.state.data?.some((task) => {
        if (task.task_type !== 'drama' || !task.enabled || task.executions?.length) return false
        if (!task.shareurl && !task.extra?.auto_search?.pending_initial_search) return false
        const age = now - (parseServerDate(task.created_at)?.getTime() ?? 0)
        return age >= 0 && age < 120_000
      })
      return pending ? 5000 : false
    },
  })
}

export function useTaskSchedulerSettingQuery() {
  return useQuery({
    queryKey: ['task-scheduler-setting'],
    queryFn: () => fetchTaskSchedulerSetting(),
  })
}

export function useMagicRegexQuery() {
  return useQuery({
    queryKey: ['magic-regex'],
    queryFn: () => fetchMagicRegex(),
  })
}
