<template>
  <section v-if="series.length" class="curve-preview" aria-label="曲线预览">
    <div ref="canvas" class="plot" role="img" :aria-label="axisName(curve.x, '横轴') + '，' + axisName(curve.y, '纵轴')" />
    <details>
      <summary>查看数值点（{{ pointCount }}）</summary>
      <div class="point-table">
        <table>
          <thead><tr><th v-if="series.length > 1" scope="col">曲线</th><th scope="col">{{ axisName(curve.x, '横轴') }}</th><th scope="col">{{ axisName(curve.y, '纵轴') }}</th></tr></thead>
          <tbody>
            <template v-for="(member, index) in series" :key="index">
              <tr v-for="([x, y], point) in member.data" :key="point">
                <td v-if="series.length > 1">{{ member.name }}</td><td>{{ x }}</td><td>{{ y }}</td>
              </tr>
            </template>
          </tbody>
        </table>
      </div>
    </details>
  </section>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { init } from '@/utils/dashboardCharts'
import { experimentLabel, experimentUnit } from '@/utils/experimentPresentation'

const props = defineProps({
  curve: { type: Object, required: true },
  names: { type: Map, required: true }
})

const canvas = ref(null)
const series = computed(() => (props.curve.series_members || []).map((member, index) => ({
  name: member.label || [props.names.get(member.sample_state_id), props.names.get(member.entity_id)].filter(Boolean).join(' · ') || '曲线 ' + (index + 1),
  data: (member.data_points || []).filter(point => Number.isFinite(point.x) && Number.isFinite(point.y)).map(point => [point.x, point.y]),
  type: 'line'
})).filter(member => member.data.length))
const pointCount = computed(() => series.value.reduce((total, member) => total + member.data.length, 0))
let chart
let resize

function axisName(axis, fallback) {
  const unit = axis?.unit_raw || axis?.unit
  return [experimentLabel(axis?.quantity || axis?.symbol || fallback), unit && unit !== '1' ? experimentUnit(unit) : ''].filter(Boolean).join(' / ')
}

onMounted(() => {
  if (!canvas.value) return
  chart = init(canvas.value)
  const textColor = getComputedStyle(canvas.value).getPropertyValue('--color-text').trim()
  chart.setOption({
    animation: false,
    textStyle: { color: textColor },
    tooltip: { trigger: 'axis', renderMode: 'richText' },
    legend: series.value.length > 1 ? { bottom: 0, textStyle: { color: textColor }, type: 'scroll' } : undefined,
    grid: { left: 66, right: 22, top: 38, bottom: series.value.length > 1 ? 67 : 45 },
    xAxis: { type: 'value', scale: true, name: axisName(props.curve.x, '横轴'), nameLocation: 'middle', nameGap: 28, nameTextStyle: { color: textColor } },
    yAxis: { type: 'value', scale: true, name: axisName(props.curve.y, '纵轴'), nameTextStyle: { color: textColor } },
    series: series.value
  })
  resize = new ResizeObserver(() => chart.resize())
  resize.observe(canvas.value)
})

onBeforeUnmount(() => {
  resize?.disconnect()
  chart?.dispose()
})
</script>

<style scoped lang="less">
.curve-preview { margin-bottom: 12px; }
.plot { width: 100%; height: 245px; }
summary { cursor: pointer; color: var(--main-color); }
.point-table { overflow: auto; max-height: 235px; margin-top: 6px; }
table { width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; }
th, td { padding: 4px 8px; border: 1px solid var(--gray-150); text-align: left; }
th { background: var(--gray-50); }
</style>
