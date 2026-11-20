// Creates an isolated copy of the existing site database and runs browser checks.
const {spawn,spawnSync}=require('node:child_process');
const fs=require('node:fs'),path=require('node:path'),net=require('node:net');
const root=path.resolve(__dirname,'../..');
const scratch=path.join(root,'app/artifacts','ui-layout-test-'+Date.now());
const py=path.join(root,'.venv-cpsat/Scripts/python.exe');
fs.mkdirSync(scratch,{recursive:true});
const copy=spawnSync(py,['-B','-c',"import sys,sqlite3; from pathlib import Path; src=sqlite3.connect(Path(sys.argv[1]).as_uri()+'?mode=ro',uri=True); dst=sqlite3.connect(sys.argv[2]); src.backup(dst); dst.close(); src.close()",path.join(root,'app/data/fit_runs.sqlite3'),path.join(scratch,'test.sqlite3')],{cwd:root,encoding:'utf8',windowsHide:true});
if(copy.status!==0)throw Error(copy.stderr);
(async()=>{
  const port=await new Promise((resolve,reject)=>{const socket=net.createServer();socket.once('error',reject);socket.listen(0,'127.0.0.1',()=>{const port=socket.address().port;socket.close(()=>resolve(port));});});
  const base='http://127.0.0.1:'+port;
  const server=spawn(py,['-B','-u','-m','fit_model.server','--port',String(port),'--db',path.join(scratch,'test.sqlite3')],{cwd:path.join(root,'app'),stdio:['ignore','pipe','pipe'],windowsHide:true});
  let stdout='',stderr='';server.stdout.on('data',b=>stdout+=b);server.stderr.on('data',b=>stderr+=b);
  try{
    for(let i=0;!stdout.includes('Care 01-06:');i++){
      if(server.exitCode!==null||i>=100)throw Error(stderr||'Test server did not start');
      await new Promise(resolve=>setTimeout(resolve,100));
    }
    const test=spawn(process.execPath,[path.join(__dirname,'test_progressive_layout.cjs')],{cwd:root,stdio:'inherit',windowsHide:true,env:{...process.env,CARE_TEST_BASE_URL:base,CARE_LAYOUT_OUTPUT:scratch}});
    process.exitCode=await new Promise(resolve=>test.once('exit',resolve))||0;
    console.log('Browser test artifacts:',scratch);
  }finally{
    const closed=new Promise(resolve=>server.once('exit',resolve));server.kill();await closed;
  }
})().catch(error=>{console.error(error);process.exitCode=1;});
