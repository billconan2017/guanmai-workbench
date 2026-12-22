<template>
  <div class="news-wire">
    <div class="wb-mode nas-tabs" role="group" aria-label="资讯类别">
      <button v-for="(title,key) in feeds" :key="key" type="button" :class="{active:feed===key}"
              :aria-pressed="feed===key" @click="feed=key">{{ title }}</button>
    </div>
    <YouziNewsPage v-if="!live && feed==='daily'" :day="day" @date="$emit('date',$event)"/>
    <NasFeed v-else :key="feed" :feed="feed" :live="live" :auto="auto"/>
  </div>
</template>

<script setup>
import { ref, watch } from 'vue'
import NasFeed from './NasFeed.vue'
import YouziNewsPage from './YouziNewsPage.vue'

defineEmits(['date'])
// Workbench keys this component by page so history navigation resets the active tab.
const props = defineProps({ day: { type: String, required: true }, live: Boolean, auto: Boolean })
const feeds = props.live
  ? { finance:'财经快讯', boards:'全网热榜' }
  : { daily:'东方财富要闻', finance:'财经快讯', boards:'全网热榜' }
const defaultFeed = props.live ? 'finance' : 'daily'
const initialFeed = new URLSearchParams(location.search).get('feed')
const feed = ref(Object.hasOwn(feeds, initialFeed) ? initialFeed : defaultFeed)
watch(feed, value => {
  const url = new URL(location.href)
  if (value === defaultFeed) url.searchParams.delete('feed')
  else url.searchParams.set('feed', value)
  if (url.href !== location.href) history.replaceState(history.state,'',url)
}, { immediate:true })
</script>

<style scoped>
.news-wire{display:grid;gap:14px;grid-template-columns:minmax(0,1fr)}
.nas-tabs{display:flex;max-width:100%;width:fit-content}
.nas-tabs button{white-space:nowrap}
</style>
