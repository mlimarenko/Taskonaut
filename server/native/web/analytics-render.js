import { esc, dollars, spendCount } from "./analytics-format"
import { formatDate, formatNumber, t } from "./i18n"
export function analyticsDate(value){return formatDate(value+'T00:00:00Z',{month:'short',day:'numeric',timeZone:'UTC'});}
export function analyticsPreset(value,today=new Date()){
  const end=new Date(Date.UTC(today.getUTCFullYear(),today.getUTCMonth(),today.getUTCDate())),start=new Date(end);
  if(value==='month')start.setUTCDate(1);
  else if(value==='last-month'){end.setUTCDate(0);start.setUTCMonth(end.getUTCMonth(),1);start.setUTCFullYear(end.getUTCFullYear());}
  else if(['7','30'].includes(value))start.setUTCDate(start.getUTCDate()-Number(value)+1);
  else return null;
  return {start:start.toISOString().slice(0,10),end:end.toISOString().slice(0,10)};
}
export function analyticsMetrics(items){return `<div class="analytics-metrics">${items.map(([label,value,note])=>`<div><span>${esc(label)}</span><strong>${esc(value)}</strong>${note?`<small>${esc(note)}</small>`:''}</div>`).join('')}</div>`;}
export function analyticsLegend(series,cumulative=false){return `<div class="analytics-legend">${series.map((s,i)=>`<span><i class="${s.line?'analytics-average-key':'analytics-color-'+i%5}"></i>${esc(s.label)}</span>`).join('')}${cumulative?`<span><i class="analytics-line-key"></i>${esc(t('billing.cumulative'))}</span>`:''}</div>`;}
export function analyticsChart(rows,series,{title,money=false,area=false,cumulative=false,line=null}={}){
  const width=960,height=260,top=18,bottom=40;
  const value=(row,key)=>Math.max(0,Number(row[key])||0),totals=rows.map(row=>series.reduce((sum,s)=>sum+value(row,s.key),0));
  const max=Math.max(0,...totals,...(line?rows.map(r=>value(r,line.key)):[]))||1,scale=10**Math.floor(Math.log10(max)),ceiling=money?Math.ceil(max/scale)*scale:Math.ceil(max/4/scale)*scale*4;
  const total=totals.reduce((a,b)=>a+b,0);
  const format=v=>money?formatNumber(v,{style:'currency',currency:'USD',maximumFractionDigits:v<1?6:2}):formatNumber(v,{maximumFractionDigits:1});
  const labels=max=>Array.from({length:5},(_,i)=>format(max*i/4));
  const primary=labels(ceiling),secondary=cumulative?labels(total):[];
  const margin=axis=>Math.max(40,...axis.map(label=>16+10*label.length));
  const left=margin(primary),right=margin(secondary);
  const plotWidth=width-left-right,plotHeight=height-top-bottom,step=plotWidth/Math.max(1,rows.length);
  const y=v=>top+plotHeight*(1-v/ceiling),x=i=>left+step*(i+.5);
  const grid=primary.map((label,i)=>{const v=ceiling*i/4;return `<line x1="${left}" x2="${width-right}" y1="${y(v)}" y2="${y(v)}" class="analytics-grid"/><text x="${left-10}" y="${y(v)+4}" text-anchor="end">${label}</text>${cumulative?`<text x="${width-right+10}" y="${y(v)+4}">${secondary[i]}</text>`:''}`;}).join('');
  let marks='';
  if(area){
    const points=rows.map((row,i)=>`${x(i)},${y(value(row,series[0].key))}`).join(' ');
    if(rows.length)marks=`<polygon points="${x(0)},${y(0)} ${points} ${x(rows.length-1)},${y(0)}" class="analytics-area"/><polyline points="${points}" class="analytics-trend"/>`;
    marks+=rows.map((row,i)=>`<circle cx="${x(i)}" cy="${y(value(row,series[0].key))}" r="3" class="analytics-point"><title>${esc(formatDate(row.date,{dateStyle:'medium',timeZone:'UTC'}))}: ${format(value(row,series[0].key))}</title></circle>`).join('');
  }else{
    marks=rows.map((row,i)=>{let sum=0;return series.map((s,j)=>{const v=value(row,s.key);sum+=v;return `<rect x="${x(i)-step*.34}" y="${y(sum)}" width="${step*.68}" height="${plotHeight*v/ceiling}" class="analytics-color-${j%5}${row.partial?' analytics-partial':''}"><title>${esc(formatDate(row.date,{dateStyle:'medium',timeZone:'UTC'}))} · ${esc(s.label)}: ${money?dollars(v):spendCount(v)}</title></rect>`;}).join('');}).join('');
  }
  if(line){const points=rows.map((row,i)=>`${x(i)},${y(value(row,line.key))}`).join(' ');marks+=`<polyline points="${points}" class="analytics-average"/>`;}
  if(cumulative){let sum=0;const points=totals.map((v,i)=>{sum+=v;return `${x(i)},${top+plotHeight*(1-sum/(total||1))}`;}).join(' ');marks+=`<polyline points="${points}" class="analytics-cumulative"/>`;if(rows.length===1)marks+=`<circle cx="${x(0)}" cy="${top+plotHeight*(1-total/(total||1))}" r="3" class="analytics-cumulative-point"/>`;}
  const stride=Math.ceil(80/step);
  const ticks=rows.map((row,i)=>i===0||i===rows.length-1||(i%stride===0&&rows.length-1-i>=stride)?`<text x="${x(i)}" y="${height-12}" text-anchor="middle">${esc(analyticsDate(row.date))}</text>`:'').join('');
  return `<div class="analytics-chart" role="region" aria-label="${esc(title)}" tabindex="0"><svg viewBox="0 0 ${width} ${height}" role="img" aria-label="${esc(t('billing.chartDescription',{title}))}"><title>${esc(title)}</title>${grid}${marks}${ticks}</svg></div>`;
}
export function analyticsCSV(rows){
  return rows.map(row=>row.map(value=>{let text=String(value??'');if(/^[\s]*[=+@-]/.test(text))text="'"+text;return '"'+text.replaceAll('"','""')+'"';}).join(',')).join('\r\n');
}
