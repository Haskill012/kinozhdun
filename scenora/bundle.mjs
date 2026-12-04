import esbuild from 'esbuild';
import fs from 'node:fs/promises';
await esbuild.build({entryPoints:['screen.tsx'],outfile:'app.js',bundle:true,minify:true,jsx:'automatic',define:{'process.env.NODE_ENV':'"production"'},plugins:[{
 name:'standalone-scenora',setup(b){
 b.onResolve({filter:/^(next-intl|\.\.\/(\.\.\/)?store|@\/shared\/lib\/utils)$/},a=>({path:a.path,namespace:'adapter'}));
 b.onLoad({filter:/.*/,namespace:'adapter'},()=>({contents:'export const useLocale=()=>"en";export const useStudioStore=f=>f({scenario:{}});export const cn=(...c)=>c.filter(Boolean).join(" ");'}));
 b.onLoad({filter:/NotificationIntro\.tsx$/},async a=>{
  const src=await fs.readFile(a.path,'utf8');
  const pos=src.indexOf('  return (',src.indexOf('  const ctl:',src.indexOf('function IosLock')));
  const card=src.slice(src.indexOf('      <div style={platter}>',pos),src.indexOf('      <span style={{ ...ctl',pos));
  return {contents:src.slice(0,pos).replace('function IosLock','export function Banner').replace('bottom: 128','top: 0').replace('const NOW:', 'const NOW:').replace(/en: "now"/g,'en: "сейчас"')+' return ('+card+');}',loader:'tsx'};
 });
 b.onLoad({filter:/platforms[\\/]Telegram\.tsx$/},async a=>({loader:'tsx',contents:(await fs.readFile(a.path,'utf8')).replace('today: "Today"','today: "Сегодня"').replace('placeholder: "Message"','placeholder: "Сообщение"').replace('typing: "typing','typing: "печатает')}));
 }}]});
