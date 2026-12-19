import { ref } from 'vue'
import { message } from 'ant-design-vue'
import { defineStore } from 'pinia'
import { configApi } from '@/apis/system_api'

export const useConfigStore = defineStore('config', () => {
  const config = ref({})
  function setConfig(newConfig) {
    config.value = newConfig
  }

  /** 乐观更新后即时保存；失败时提示并回读服务端当前值还原 UI，回读失败保持乐观值不二次报错。 */
  function setConfigValue(key, value) {
    config.value[key] = value
    configApi.updateConfigBatch({ [key]: value }).then((data) => {
      console.debug('Success:', data)
      setConfig(data)
    }).catch(async (error) => {
      message.error(error?.message || '配置保存失败')
      try {
        await refreshConfig()
      } catch {
        // 回读失败保持当前显示，不产生二次 unhandled rejection
      }
    })
  }

  async function refreshConfig() {
    const data = await configApi.getConfig()
    console.log('config', data)
    setConfig(data)
    return data
  }

  return { config, setConfigValue, refreshConfig }
})
