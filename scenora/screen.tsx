import React from 'react';
import {createRoot} from 'react-dom/client';
import {flushSync} from 'react-dom';
import {Telegram,telegramIosMotion} from './vendor/src/features/studio/components/platforms/Telegram';
import {Banner} from './vendor/src/features/studio/export/NotificationIntro';
import {draftAt} from './vendor/src/features/studio/playback/compose';

const root=createRoot(document.getElementById('root')!);
const clamp=(x:number)=>Math.max(0,Math.min(1,x));
const ease=(x:number)=>1-(1-clamp(x))**3;
const avatar='data:image/svg+xml,'+encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="32" fill="#16352d"/><text x="32" y="46" text-anchor="middle" font-family="sans-serif" font-size="41" font-weight="bold" fill="#deff72">К</text></svg>');
const them={name:'КиноЖдун',avatar};
window.paint=(ms:number,title:string,series=false)=>{
 const events=[
  [1050,'me',title],
  [1660,'them',title+(series?'\nСериал':'\nФильм')],
  [3150,'them','🍿 МОЙ КИНОЖДУН\n1. '+title]
 ] as const;
 const messages=events.map(([at,sender,text],i)=>({id:String(i),type:'text',sender,text,time:'14:04',status:'read',at}));
 const shown=messages.filter(m=>m.at<=ms);
 const playback={messages:shown,typing:false,clockMs:ms,isLive:false,statusOf:()=> 'read',draft:ms<1050?{text:draftAt(title,clamp(ms/740))}:null};
 const notice={name:'КиноЖдун',platform:'telegram',theme:'light',device:'iphone',lang:'en',text:'«'+title+'» — '+(series?'вышла новая серия':'премьера состоялась'),avatar};
 const scenario={device:'iphone',me:{name:'Вы'},them,messages,theme:'light',presence:'offline',lastSeenText:'бот'};
 flushSync(()=>root.render(<>
 <div id="phone" style={{opacity:ease(ms/160)}}><Telegram scenario={scenario} playback={playback} lang="en" rtl={false}/></div>
 {ms>=3910&&<div id="notice"><Banner n={notice} t={420+Math.min(ms-3910,900)}/><span>Пример уведомления</span></div>}
 {ms>=5400&&<div id="cta" style={{opacity:ease((ms-5400)/220)}}>Открой бота кнопкой под видео</div>}
 </>));
 document.body.classList.toggle('tracked',ms>=3070);
 document.body.classList.toggle('series',series);
 document.body.classList.toggle('press',ms>=2750&&ms<3040);
 document.body.classList.toggle('send',ms>=890&&ms<1040);
 for(const m of shown){
  const row=document.querySelector('[data-mid="'+m.id+'"]');
  if(row) Object.assign(row.style,telegramIosMotion.enterStyle(clamp((ms-m.at)/telegramIosMotion.enterMs),m.sender==='me',false));
 }
};
