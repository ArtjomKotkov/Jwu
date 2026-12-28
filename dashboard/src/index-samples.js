// Fixtures for the UI only. These do not describe a Jwu API or read source files.
export const indexSamples = [
  {state:'running', updated:'14:31', folders:[
    {name:'api', state:'ready', files:1240, total:1240, updated:'14:30'},
    {name:'web', state:'running', files:624, total:800, updated:'14:31'},
    {name:'tests', state:'ready', files:160, total:160, updated:'14:28'},
  ]},
  {state:'partial', updated:'13:48', folders:[
    {name:'api', state:'ready', files:451, total:451, updated:'13:48'},
    {name:'web', state:'error', message:'Не удалось прочитать каталог по SSH. Последний успешный проход в 12:14.'},
    {name:'tests', state:'stale', files:82, total:82, updated:'12:14', message:'После индексации изменилась ветка.'},
  ]},
  {state:'empty',folders:[]},
]
