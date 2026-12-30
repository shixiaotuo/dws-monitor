'use strict';
const $=id=>document.getElementById(id);
const esc=v=>String(v??'—').replace(/[&<>"']/g,x=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[x]));
const fmt=t=>new Date(t*1000).toLocaleString('sv-SE',{hour12:false});
const num=v=>v==null?'—':Number(v).toFixed(2);
const pages=[
 ['运行概览','M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z'],
 ['活跃 SQL','M2 12h5l3-8 4 16 3-8h5'],
 ['长时间 SQL','M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 6v6l4 2'],
 ['锁等待链','M5 10h14v11H5zM8 10V7a4 4 0 0 1 8 0v3M12 14v3'],
 ['CPU 定位','M5 5h14v14H5zM9 9h6v6H9zM9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3M19 9h3m-3 6h3'],
 ['I/O 定位','M7 21V3L2 8M7 3l5 5M17 3v18l5-5m-5 5-5-5'],
 ['数据倾斜','M4 21V10h3v11zM11 21V3h3v18zM18 21v-6h3v6z'],
 ['主机与磁盘','M3 7h18v12H3zM3 14h18M16 16.5h2M3 7l3-4h12l3 4'],
 ['历史 SQL','M3 4v6h6M3 10a9 9 0 1 1 1 7M12 7v5l4 3'],
 ['巡检报告','M5 3h10l4 4v14H5zM9 11h6m-6 4h6M14 3v5h5']
];
$('nav').innerHTML=pages.map(([title,d],i)=>
 ({0:'监控',4:'资源分析',8:'回溯'}[i]?`<small>${({0:'监控',4:'资源分析',8:'回溯'})[i]}</small>`:'')+
 `<button data-page="${i}"><svg viewBox="0 0 24 24"><path d="${d}"/></svg>${title}</button>`).join('');
let page=0,paused=false,at=0,data,rows=[],off=0,seq=0,historyEnd=0;
function link(i,label='查看全部 →'){return `<button data-page="${i}">${label}</button>`}
const panel=(title,html,other='')=>`<section class="box"><div class="row"><h2>${title}</h2>${other}</div>${html}</section>`;
function grid(list,cols,empty='本次采样没有记录'){
 if(!list.length)return `<div class="empty">${esc(empty)}</div>`;
 const html=list.map(r=>`<tr data-detail="${rows.push(r)-1}">${cols.map(([name,key])=>
  `<td class="${key==='sql'?'code':''}">${typeof key==='function'?key(r):esc(r[key])}</td>`).join('')}</tr>`).join('');
 return `<div class="wrap"><table><thead><tr>${cols.map(([n])=>'<th>'+n+'</th>').join('')}</tr></thead><tbody>${html}</tbody></table></div>`;
}
const sql=['SQL 摘要','sql'],node=['节点','node'],pid=['PID','pid'],user=['用户','user'],qid=['Query ID','qid'];
const badge=(txt,bad)=>`<span class="pill ${bad?'warn':''}">${esc(txt)}</span>`;
const duration=['运行时间',r=>badge(r.seconds+' s',r.long)];
const activeCols=[duration,node,pid,user,['数据库','db'],sql,qid,['应用','app'],['等待',r=>esc(r.waiting)],['开始时间','started']];
const colors=['#078d80','#e59632','#7662d1','#3982d4'];
function plot(keys,mini=false){
 const series=data.trend, w=600,h=180;
 const max=Math.max(1,...series.flatMap(r=>keys.map(k=>r[k]||0)));
 const x=i=>i*w/Math.max(1,series.length-1),y=v=>h-v/max*(h-16)-3;
 const grid=mini?'':[0,.5,1].map(v=>`<path stroke="#e7edf3" stroke-dasharray="4 4" d="M0 ${y(max*v)}h600"/><text x="-9" y="${y(max*v)+3}" fill="#738699" font-size="11" text-anchor="end">${max*v}</text>`).join('');
 const paths=keys.map((k,j)=>{
   let d='',move=true;
   series.forEach((r,i)=>{
     if(r[k]==null){move=true;return}
     if(i&&r.ts-series[i-1].ts>data.settings.interval*2)move=true;
     d+=(move?'M':'L')+x(i)+' '+y(r[k])+' ';move=false;
   });
   const color=colors[['active','slow','waits','disk'].indexOf(k)]||colors[j];
   return `<path d="${d}" stroke="${color}" stroke-width="2" vector-effect="non-scaling-stroke" fill="none" stroke-linejoin="round"/>`;
 }).join('');
 const hover=mini?'':series.map((r,i)=>`<rect data-ts="${r.ts}" x="${x(i)-w/series.length/2}" width="${w/series.length+1}" height="180" opacity="0" cursor="pointer"><title>${fmt(r.ts)}　活跃 ${r.active??'—'}　长 SQL ${r.slow??'—'}　锁等待 ${r.waits??'—'}</title></rect>`).join('');
 return `<svg class="${mini?'':'chart'}" viewBox="${mini?'0 0 600 180':'-42 0 644 188'}" preserveAspectRatio="none">${grid+paths+hover}</svg>`;
}
function overview(s,m){
 let cards=[['活跃 SQL','active','当前可见会话',1],['长时间 SQL','slow','≥ '+data.settings.long_seconds+' 秒',2],
 ['锁等待','waits','等待会话数',3],['磁盘使用率','disk','最高使用率',7]];
 let html='<div class="cards">'+cards.map(([label,k,n,i])=>
 `<button class="card" data-page="${i}">${label}<b class="${(i===7?m[k]>=data.settings.disk_pct:i!==1&&m[k]>0)?'hot':''}">${m[k]??'—'}${i===7&&m[k]!=null?'%':''}</b>${at?'':plot([k],true)}<small>${n}</small></button>`).join('')+'</div>';
 const legend='<div class="legend">'+cards.slice(0,3).map(([n],i)=>`<span style="--tone:${colors[i]}">${n}</span>`).join('')+'</div>';
 const top=s.cpu.filter(r=>r.cores!=null).slice(0,5);
 const ranks=top.map(r=>`<div class="rank" data-detail="${rows.push(r)-1}"><span>${esc(r.user)} · ${esc(r.pid)} · ${esc(r.source)}</span><strong>${num(r.cores)} 核</strong><div class="track"><i style="width:${100*r.cores/Math.max(.01,top[0].cores)}%"></i></div></div>`).join('');
 if(!at)html+='<div class="split">'+panel('会话趋势',plot(['active','slow','waits'])+
 `<div class="axis"><span>${data.trend.length?fmt(data.trend[0].ts).slice(11):''}</span><span>单击曲线区域回放采样</span><span>${fmt(s.ts).slice(11)}</span></div>`,legend)+
 panel('CPU 占用排行',ranks||'<p>尚无可计算增量的连续样本</p>',link(4,'详情'))+'</div>';
 return html+panel('运行最久的 SQL',grid(s.active.slice(0,8),activeCols.slice(0,6)),link(1));
}
function display(hist){
 const {sample:s,settings:c,summary:m}=data;
 rows=[];
 $('title').textContent=pages[page][0];
 document.querySelectorAll('nav button').forEach((b,i)=>b.classList.toggle('on',i===page));
 $('mode').textContent=s.mode==='demo'?'模拟数据':'只读采集';
 $('mode').className=s.mode==='demo'?'demo':'';
 $('time').textContent=(at?'历史快照　':'采样时间　')+fmt(s.ts)+'　·　周期 '+c.interval+' 秒';
 $('pause').textContent=at?'返回实时':paused?'继续刷新':'暂停刷新';
 let alerts=Object.entries({...s.errors,...data.status}).map(([k,v])=>esc(k)+' · '+esc(v));
 if(data.stale)alerts.unshift('采样已过期');
 if(at)alerts.unshift('正在回放历史快照，点击「返回实时」退出');
 $('warning').innerHTML=alerts.length?'<div class="notice">'+alerts.join('　 /　 ')+'</div>':'';
 let body='',note='';
 switch(page){
 case 0:body=overview(s,m);break;
 case 1:case 2:
 note='按运行时长降序。单击任意一行查看 SQL 详情。等待标志包括锁或节点等待。';
 body=grid(s.active.filter(r=>page===1||r.long),activeCols);break;
 case 3:note=(s.lock_source||'不可用')+'。从左到右为等待方到阻塞方，链路按节点区分。';
 body=grid(s.locks,[node,['等待链 · PID','path'],['状态','status'],['锁模式','mode'],['类型','kind'],['对象','object'],qid,sql,['直接阻塞方最近 SQL',r=>esc((r.holder_sql||'—').slice(0,80))]]);break;
 case 4:note='连续样本的 CPU 时间增量折算为平均占用核数。WLM 与 Linux 独立展示，请勿相加。';
 body=grid(s.cpu,[['平均核数',r=>num(r.cores)],['来源','source'],node,pid,user,['累计 ms','cpu_ms'],qid,sql],
 '没有 WLM 或主机 CPU 样本，请核对负载跟踪与权限');break;
 case 5:note=(data.agentless?'已读取 / 可匹配线程　'+(s.coverage||'—')+'。':'未启用 SSH 无代理采集，仅显示 I/O 等待。')+' 读写为连续匹配线程的 MiB/s，等待线程数不代表吞吐量。';
 body=grid(s.io,[['读 MiB/s',r=>num(r.read)],['写 MiB/s',r=>num(r.write)],['等待线程','waits'],['事件示例','event'],['差分线程','tasks'],node,pid,qid,sql]);break;
 case 6:note=(s.skew_at?'扫描时间　'+fmt(s.skew_at):c.skew_interval?'尚无扫描结果':'未开启全库扫描，评估开销后配置 skew_interval')+'。倾斜率 = (最大值 − 最小值) / 平均值。';
 body=grid(s.skew,[['倾斜率',r=>badge(num(r.ratio),r.alert)],['模式','schema'],['表','table'],['大小 GiB',r=>num(r.bytes/2**30)],['最大 / 平均',r=>num(r.max_ratio)]]);break;
 case 7:note=(s.mode==='demo'?'模拟主机数据，未发起 SSH 连接':(data.agentless?'按清单无代理采集，点击主机行查看各实例 PID':'未启用集群主机采集'))+'。告警阈值 '+c.disk_pct+'%。';
 const topo=s.topology;
 const changes=topo?.moves||[];
 if(topo)note+=' DN 归属匹配 '+topo.matched+' / '+topo.total+'，本轮按实际进程调整 '+changes.length+' 个。';
 body=(s.hosts?.length?'<h3>无代理主机状态 · '+s.hosts.filter(h=>!h.error).length+' / '+s.hosts.length+' 正常</h3>'+grid(s.hosts,[['清单名称','alias'],['采集方式',r=>esc(r.transport||'SSH')],['实际主机','host'],['可读实例','instances'],['已读线程','tasks'],['可读路径','disks'],['状态',r=>badge(r.error||'正常',!!r.error)]])+(changes.length?'<h3>DN 归属调整 · 仅本轮映射</h3>'+grid(changes,[['实例','node'],['原清单主机','old'],['实际主机','new'],['实际数据目录','directory']]):'')+'<h3>磁盘用量</h3>':'')+grid(s.disks,[['主机','host'],['挂载路径','path'],['使用率',r=>badge(r.error||r.pct+'%',r.alert||r.error)],['剩余 GiB',r=>r.free==null?'—':num(r.free/2**30)],['容量 GiB',r=>r.total?num(r.total/2**30):'—']]);break;
 case 8:note='每行是一次活跃采样，保留 '+c.keep_days+' 天。短语句可能未被采到。';
 body=grid(hist.rows,[['采样时间',r=>`<button data-ts="${r.ts}">${fmt(r.ts)}</button>`],node,pid,['用户','username'],['秒','seconds'],qid,sql])+
 `<div class="row paging"><button id="prev" ${off?'':'disabled'}>上一页</button>第 ${1+off/100} 页<button id="next" ${hist.more?'':'disabled'}>下一页</button></div>`;break;
 case 9:note='按服务器本地时间每日 '+c.report_time+' 汇总此前 24 小时内的样本。';
 body=data.reports.map(f=>`<p><a target="_blank" rel="noopener" href="/${esc(f)}">${f.startsWith('manual')?'手动报告':'每日巡检'}　${esc(f.slice(7,17))}　↗</a></p>`).join('')||'<div class="empty">尚无巡检报告</div>';break;
 }
 $('content').innerHTML=page?panel(pages[page][0],'<p>'+esc(note)+'</p>'+body):body;
}
async function api(url){
 const res=await fetch(url,{cache:'no-store'});
 const obj=await res.json();if(!res.ok)throw Error(obj.error);return obj;
}
async function load(){
 const token=++seq;
 try{
  const d=await api('/api/state'+(at?'?ts='+at:''));
  let hist;
  if(page===8){
   const end=historyEnd||Math.floor(Date.now()/1000);
   hist=await api('/api/history?'+new URLSearchParams({q:$('q').value,start:end-3600*Number($('range').value),end,offset:off}));
  }
  if(token!==seq)return;
  data=d;display(hist);$('offline').textContent='';
 }catch(e){if(token===seq)$('offline').textContent='读取失败，'+e.message+'。请检查服务及本地存储。';}
}
function go(i){
 page=i;off=0;historyEnd=0;$('filters').hidden=i!==8;
 if(i===8){at=0;historyEnd=Math.floor(Date.now()/1000)}
 load();
}
document.addEventListener('click',e=>{
 const b=e.target.closest('[data-page],[data-ts],[data-detail],button');
 if(!b)return;
 const d=b.dataset;
 if(d.page!=null)return go(+d.page);
 if(d.ts){at=+d.ts;paused=true;return go(0)}
 if(d.detail!=null){
  const r=rows[+d.detail];
  $('text').textContent=Object.entries(r).map(([k,v])=>k==='pids'&&v?
   '实例 PID\n'+(Object.entries(v).map(([n,p])=>'  '+n+'　'+(p??'不可读')).join('\n')||'  —'):
   k+'　'+(v??'—')).join('\n');
  $('detail').showModal();return;
 }
 if(b.id==='close')return $('detail').close();
 if(b.id==='pause'){paused=at?false:!paused;at=0;if(paused){$('pause').textContent='继续刷新';return}}
 else if(b.id==='refresh'){if(page===8)return go(8)}
 else if(b.id==='prev'||b.id==='next')off+=b.id==='prev'?-100:100;
 else return;
 load();
});
$('filters').onsubmit=e=>{e.preventDefault();go(8)};
async function repeat(){
 if(!paused&&page!==8&&!document.hidden)await load();
 setTimeout(repeat,1000*(data?.settings.interval||5));
}
repeat();
