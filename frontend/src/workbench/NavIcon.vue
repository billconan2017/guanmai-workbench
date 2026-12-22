<template><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path :d="paths[name]||paths.overview"/></svg></template>
<script setup>
defineProps({name:String})
const newsIcon='M5 5h16v13a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V9h2M6 5v13M9 9h4v4H9zM16 9h2M16 13h2M9 16.5h9'
const paths={
 wire:newsIcon, news:newsIcon,
 auction:'M4 19h16 M6 15V9 M10 15V5 M14 15v-4 M18 15V7',
 diary:'M5 3h15v18H5z M3 7h4 M3 12h4 M3 17h4 M10 14l3-4 2 2 3-5 M10 17h7',
 mood:'M2 12h5l3-7 4 14 3-7h5',
 dragon:'M4 20V9h4v11z M10 20V4h4v16z M16 20V7h4v13z',
 capital:'M3 8h16l-4-4 M21 16H5l4 4',
 sector:'M3 3h10v8H3z M16 3h5v8h-5z M3 14h6v7H3z M12 14h9v7h-9z',
 system:'M3 4h18v12H3z M12 16v4 M8 20h8 M7 10h2l2-3 2 6 2-3h2',overview:'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',screen:'M4 6h16 M4 12h16 M4 18h16 M8 3v6 M16 9v6 M10 15v6',strategy:'M12 3v5 M5 13V8h14v5 M2 14h6v6H2z M16 14h6v6h-6z',replay:'M4 10a8 8 0 1 1 1 8 M4 4v6h6 M12 7v5l3 2',execution:'M3 5h18v15H3z M3 9h18 M15 12h6v5h-6z',research:'M3 17l6-6 4 3 7-10 M14 4h6v6 M3 21h18',plans:'m12 3 2.8 5.7 6.2.9-4.5 4.4 1.1 6.2-5.6-2.9-5.6 2.9 1.1-6.2L3 9.6l6.2-.9z',review:'M5 3h14v18H5z M8 7h8 M8 11h8 M8 15h5',data:'M3 6c0-4 18-4 18 0s-18 4-18 0v12c0 4 18 4 18 0V6 M3 12c0 4 18 4 18 0',five:'M4 7h16 M4 12h16 M4 17h16 M6 7v10 M12 7v10 M18 7v10',minute:'M3 20h18 M4 16l4-6 4 3 4-7 4 6',industry:'M3 3h8v8H3z M13 3h8v5h-8z M13 10h8v11h-8z M3 13h8v8H3z',pool:'M4 5h16v6H4z M4 13h16v6H4z M7 8h2 M7 16h2',fundflow:'M3 17l5-5 4 3 3-5 6 4 M4 7v3 M20 7l-3 3',youzi:'M3 5c3-2 6 2 9 0s6 2 9 0v14c-3 2-6-2-9 0s-6-2-9 0z M8 10h8 M8 14h5',risk:'M12 3l9 4v6c0 4-4 6-9 8-5-2-9-4-9-8V7z M12 9v5 M12 16.5v.5'}
</script>
