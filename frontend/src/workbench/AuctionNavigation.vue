<template>
  <nav class="mp-tabs auction-nav" aria-label="竞价榜单">
    <div class="auction-home">
      <button type="button" data-tab="summary" :aria-pressed="view==='summary'" :class="{selected:view==='summary'}" @click="emit('select','summary')">
        <svg aria-hidden="true" width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5">
          <rect x="1.5" y="1.5" width="5" height="5" rx="1"/><rect x="9.5" y="1.5" width="5" height="5" rx="1"/>
          <rect x="1.5" y="9.5" width="5" height="5" rx="1"/><rect x="9.5" y="9.5" width="5" height="5" rx="1"/>
        </svg>
        概览
      </button>
      <button v-if="late" type="button" data-tab="lateBoards" :aria-pressed="view===late.id" :class="{selected:view===late.id}"
        @click="emit('select',late.id)">{{ late.label }}<small>{{ late.count }}</small></button>
    </div>
    <div v-for="group in groups" :key="group.name" class="auction-group" role="group" :aria-label="group.name" :data-session="group.id">
      <div class="auction-session">{{group.name}}<time>{{group.time}}</time></div>
      <div class="auction-choices">
        <button v-for="item in group.items" :key="item.id" type="button" :data-tab="item.id"
          :aria-pressed="view===item.id" :class="{selected:view===item.id}" :aria-label="item.label"
          :title="item.label" @click="emit('select',item.id)">
          <span>{{item.caption}}</span><small v-if="item.count!=null">{{item.count}}</small>
        </button>
      </div>
    </div>
  </nav>
</template>
<script setup>
import {computed} from 'vue'
const props=defineProps({sections:{type:Array,required:true},view:{type:String,required:true}})
const emit=defineEmits(['select'])
const late=computed(()=>props.sections.find(s=>s.id==='lateBoards'))
const groups=computed(()=>[
  {id:'morning',name:'早盘竞价',time:'09:25',items:props.sections.filter(s=>s.group==='早盘竞价')},
  {id:'close',name:'尾盘竞价',time:'15:10 后',items:props.sections.filter(s=>s.group==='尾盘')},
])
</script>
