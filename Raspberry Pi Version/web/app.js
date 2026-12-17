const $ = id => document.getElementById(id);
let state = {}, lastLog = 0, shownFrame = -1, selected = null, flipped = false, terminalLines = [];
let edgePoints = [], edgeSelecting = false, testSquares = [], currentAngles = [];
const PIECE = {p:'pawn',n:'knight',b:'bishop',r:'rook',q:'queen',k:'king'};
const geometry = [
  ['board_origin_x_mm','a1 center X (mm)'],['board_origin_y_mm','a1 center Y (mm)'],['square_mm','Square size (mm)'],
  ['board_surface_z_mm','Board surface Z (mm)'],['base_height_mm','Shoulder height (mm)'],['upper_arm_mm','Upper arm (mm)'],
  ['forearm_mm','Elbow to wrist tilt axis (mm)'],['tool_length_mm','Gripper length (mm)'],['board_yaw_deg','Board yaw (deg)'],
  ['approach_height_mm','Travel height (mm)'],['gripper_open_deg','Gripper open (deg)'],['gripper_closed_deg','Gripper closed (deg)'],['move_ms','Segment time (ms)']
];
const servoKeys = ['us0','us180','lo','hi','home','zero','direction','vmax','acc'];
const servoLabels = ['نبضة 0°','نبضة 180°','أدنى زاوية','أعلى زاوية','HOME','الصفر','الاتجاه ±1','أقصى سرعة','التسارع'];

async function api(path, body) {
  const r = await fetch(path, {method:body?'POST':'GET',headers:body?{'Content-Type':'application/json'}:{},body:body?JSON.stringify(body):undefined,cache:'no-store'});
  if (!r.ok) { let message = r.statusText; try { message = (await r.json()).error || message; } catch {} throw new Error(message); }
  return r.headers.get('content-type')?.includes('json') ? r.json() : r.text();
}
async function action(name, data={}) { try { await api('/api/action',{action:name,...data}); } catch(e) { appendLocal(`ERROR ${e.message}`); } }
async function command(value) { try { await api('/api/command',{command:value}); } catch(e) { appendLocal(`ERROR ${e.message}`); } }

function boardSquares(board, isTest=false) {
  const root=$(isTest?'testBoard':'chessBoard'); root.replaceChildren();
  for(let row=0;row<8;row++) for(let col=0;col<8;col++) {
    const fileIndex=flipped?col:7-col, rank=flipped?row:7-row;
    const square=String.fromCharCode(97+fileIndex)+(rank+1), piece=board?.[square];
    const cell=document.createElement('button'); cell.type='button'; cell.className='square '+(((fileIndex+rank)%2)?'light':'dark'); cell.dataset.square=square;
    if(!isTest && state.last_move?.includes(square)) cell.classList.add('last-move');
    if(!isTest && selected===square) cell.classList.add('selected');
    if(isTest && testSquares[0]===square) cell.classList.add('from');
    if(isTest && testSquares[1]===square) cell.classList.add('to');
    if((col===0 && !flipped)||(col===7&&flipped)) {const c=document.createElement('span');c.className='coord';c.textContent=rank+1;cell.append(c);}
    if(!isTest && row===7){const c=document.createElement('span');c.className='coord file-coord';c.textContent=String.fromCharCode(97+fileIndex);cell.append(c);}
    if(piece) {const img=document.createElement('img');img.src=`/models/chess2d/${piece[0]==='w'?'white':'black'}_${PIECE[piece[1]]}.png`;img.alt=piece;cell.append(img);}
    if(isTest) cell.addEventListener('click',()=>testSquare(square));
    else cell.addEventListener('click',()=>boardClick(square));
    root.append(cell);
  }
  if(!isTest) requestAnimationFrame(fitChessBoard);
}
function fitChessBoard(){const host=$('chessBoard')?.parentElement,board=$('chessBoard');if(!host||!board)return;const size=Math.floor(Math.min(host.clientWidth-10,host.clientHeight-10));if(size>0){board.style.width=`${size}px`;board.style.height=`${size}px`;}}
function boardClick(square) {
  const piece=state.pieces?.[square];
  if(!selected) { if(piece && piece[0]===(state.turn==='white'?'w':'b')) {selected=square;boardSquares(state.pieces);} return; }
  if(square===selected) {selected=null;boardSquares(state.pieces);return;}
  const uci=selected+square;
  const matches=(state.legal_moves||[]).filter(m=>m.startsWith(uci));
  if(matches.length===1) action('board-move',{move:matches[0]});
  else if(matches.length>1) { const promotion=prompt('Promote to: q, r, b, or n','q'); if(promotion) action('board-move',{move:uci+promotion.toLowerCase()[0]}); }
  else if(piece && piece[0]===(state.turn==='white'?'w':'b')) selected=square;
  else selected=null;
  boardSquares(state.pieces);
}
function testSquare(square) {
  if(testSquares.length!==1) { testSquares=[square]; $('testSelection').textContent=`From: ${square}. Click the destination.`; }
  else { testSquares.push(square); $('testSelection').textContent=`${testSquares[0]} → ${square}. Press Move to start.`; }
  boardSquares({},true);
}
function drawOccupancy(id, observed, expected) {
  const root=$(id); root.replaceChildren();
  for(let r=0;r<8;r++) for(let c=0;c<8;c++) {
    const cell=document.createElement('div'); cell.className='occupancy-cell '+(((r+c)%2)?'dark':'light');
    const actual=observed?.[r]?.[c], target=expected?.[r]?.[c];
    if(actual!==undefined && target!==undefined) cell.classList.add(actual>=3?'uncertain':actual===target?'match':'different');
    let kind=null;
    if(actual===1) kind='white'; else if(actual===2) kind='black'; else if(actual===3) kind='unknown'; else if(actual===4) kind='hollow'; else if(target===1||target===2) kind='hollow';
    if(kind){const dot=document.createElement('span');dot.className='occ-dot '+kind;cell.append(dot);}
    root.append(cell);
  }
}
function drawArm() {
  const svg=$('armPreview'), axes=state.arm_config?.axes||[], g=state.arm_config||{};
  const q1=((currentAngles[1]??90)-Number(axes[1]?.zero??0))/(Number(axes[1]?.direction??1)<0?-1:1)-Number(axes[1]?.offset??0);
  const q2=((currentAngles[2]??180)-Number(axes[2]?.zero??40))/(Number(axes[2]?.direction??1)<0?-1:1)-Number(axes[2]?.offset??0);
  const l1=Number(g.upper_arm_mm||119),l2=Number(g.forearm_mm||125),scale=Math.min(450/Math.max(1,l1+l2),205/Math.max(1,l1+l2));
  const ox=95,oy=235,ex=ox+l1*scale*Math.cos(q1*Math.PI/180),ey=oy-l1*scale*Math.sin(q1*Math.PI/180),tx=ex+l2*scale*Math.cos((q1+q2)*Math.PI/180),ty=ey-l2*scale*Math.sin((q1+q2)*Math.PI/180);
  svg.innerHTML=`<line x1="20" y1="240" x2="780" y2="240" stroke="#293A52"/><line x1="${ox}" y1="${oy}" x2="${ex}" y2="${ey}" stroke="#35B8A6" stroke-width="14" stroke-linecap="round"/><line x1="${ex}" y1="${ey}" x2="${tx}" y2="${ty}" stroke="#E6B65C" stroke-width="12" stroke-linecap="round"/>${[[ox,oy],[ex,ey],[tx,ty]].map(([x,y])=>`<circle cx="${x}" cy="${y}" r="9" fill="#E7EEF7"/>`).join('')}`;
  $('workspaceSummary').textContent=`تغطية الرقعة: ${state.workspace?.reachable_count??'—'}/64 خانة · أقصى مدى نظري ${state.workspace?.arm_max_reach_mm??'—'} مم`;
}
function renderGeometry() {
  const root=$('geometryFields'); root.replaceChildren();
  for(const [key,label] of geometry){const wrap=document.createElement('label');wrap.className='field';wrap.textContent=label;const input=document.createElement('input');input.type='number';input.step='any';input.dataset.geometry=key;input.value=state.arm_config?.[key]??'';wrap.append(input);root.append(wrap);}
}
function renderMoves() {
  if(!state.moves?.length){$('moves').textContent='(no moves yet)';return;}
  const lines=[];
  state.moves.forEach((san,i)=>{if(i%2===0)lines.push(`${Math.floor(i/2)+1}. ${san}`);else lines[lines.length-1]+=`   ${san}`;});
  $('moves').textContent=lines.join('\n');
}
async function saveSettings(){try{await api('/api/settings',{show_grid:true,verify_stockfish_moves:true});}catch(e){$('edgeStatus').textContent=e.message;}}
function updateFrame(id,force=false){if(id<0||(!force&&id===shownFrame))return;shownFrame=id;const overlay=edgeSelecting?0:1,crop=edgeSelecting?0:1;$('visionFrame').src=`/frame.jpg?id=${id}&overlay=${overlay}&crop=${crop}&t=${Date.now()}`;}
async function refreshState(){
  try {
    state=await api('/api/state');
    if(!refreshState.flipReady){flipped=!!state.flipped;refreshState.flipReady=true;}
    $('engineChip').textContent=`Engine: ${state.engine_status||state.engine}`;$('usbChip').textContent=`USB: ${state.usb_connected?'connected':'waiting'}`;$('cameraChip').textContent=`Camera: ${state.camera_connected?'connected':'off'}`;$('armChip').textContent=`Arm: ${state.arm_label}`;
    $('playCameraStatus').textContent=state.camera_status;$('panelStatus').textContent=state.panel_status||'LCD and buttons share the camera bridge.';$('armPageStatus').textContent=state.arm_status_text;$('playArmStatus').textContent=state.arm_status_text;
    $('engineStatus').textContent=state.engine_status;$('evaluation').textContent=`Evaluation: ${state.evaluation||'—'}`;$('gameMessage').textContent=state.game_message|| (state.turn==='white'?'You play White. Click a piece, or type a move.':'Stockfish is playing Black.');
    $('playButton').textContent=state.play_label||'Play';$('motorButton').textContent=state.motors?'Release motors':'Enable motors';$('playMotorButton').textContent=state.motors?'Release motors':'Enable motors';$('jogStatus').textContent=state.jog_status||'Jog is available after the motors are enabled.';
    $('skill').value=state.skill??10;$('thinkMs').value=state.think_ms??700;$('calibrationConfirmed').checked=!!state.arm_config?.calibration_confirmed;
    if(state.frame_id>shownFrame) updateFrame(state.frame_id);
    if(state.vision_settings && refreshState.settingsKey!==JSON.stringify(state.vision_settings)){refreshState.settingsKey=JSON.stringify(state.vision_settings);if(shownFrame>=0)updateFrame(shownFrame,true);}
    const fenKey=state.fen+':'+flipped;if(refreshState.boardKey!==fenKey){refreshState.boardKey=fenKey;selected=null;boardSquares(state.pieces||{});renderMoves();}
    if(refreshState.testReady!==true){boardSquares({},true);renderGeometry();refreshState.testReady=true;}
    if(refreshState.armConfigKey!==JSON.stringify(state.arm_config)){refreshState.armConfigKey=JSON.stringify(state.arm_config);renderGeometry();currentAngles=state.current_angles||state.arm_config.axes.map(a=>Number(a.home));drawArm();}
    drawOccupancy('playOccupancy',state.observed_grid,state.expected_grid);
    $('playOccupancyStatus').textContent=state.occupancy_status||'Waiting for a camera frame';
    if(state.edge_mode && !edgeSelecting){edgeSelecting=true;edgePoints=[];$('visionFrameWrap').classList.add('selecting');$('edgeStatus').textContent='Click four board corners in order: top-left, top-right, bottom-right, bottom-left.';updateFrame(shownFrame,true);}
  } catch(e) { $('cameraChip').textContent='Camera: web reconnecting'; }
  setTimeout(refreshState,700);
}
function renderTerminal(){const filter=$('terminalFilter').value;const visible=filter==='All'?terminalLines:terminalLines.filter(x=>x.source===filter);$('terminalOutput').textContent=visible.map(x=>x.text).join('\n')+'\n';$('terminalOutput').scrollTop=$('terminalOutput').scrollHeight;}
function appendLocal(text){terminalLines.push({source:'System',text:`[System] ${text}`});if(terminalLines.length>2000)terminalLines.shift();renderTerminal();}
async function refreshLogs(){try{const data=await api('/api/logs?after='+lastLog);for(const item of data.items){const t=item.text;let source='System';if(t.startsWith('[VISION]'))source=/^\[VISION\]\s*(Bridge:|Camera |JPEG_|CAPTURE_|FRAME )/i.test(t)?'Camera':'Vision';else{const m=t.match(/^\[([A-Za-z][A-Za-z0-9 _-]*)\]/);if(m&&['Arm','Vision','Camera','Game','Stockfish','Panel','System','Input'].includes(m[1]))source=m[1];}terminalLines.push({source,text:t});lastLog=item.id;}if(terminalLines.length>2000)terminalLines=terminalLines.slice(-2000);renderTerminal();}catch{}setTimeout(refreshLogs,600);}

document.querySelectorAll('.tab').forEach(b=>b.addEventListener('click',()=>{document.querySelectorAll('.tab').forEach(x=>x.classList.toggle('active',x===b));document.querySelectorAll('.page').forEach(x=>x.classList.toggle('active',x.id===`page-${b.dataset.page}`));if(b.dataset.page==='play')updateFrame(shownFrame,true);}));
document.querySelectorAll('[data-action]').forEach(b=>b.addEventListener('click',async()=>{
  const name=b.dataset.action;
  if(name==='flip'){flipped=!flipped;boardSquares(state.pieces||{});action('flip');return;}
  if(name==='clear-test'){testSquares=[];$('testSelection').textContent='Click a source square, then a destination.';boardSquares({},true);return;}
  if(name==='test-move'){if(testSquares.length===2)action('test-move',{source:testSquares[0],destination:testSquares[1]});else $('testSelection').textContent='Select a source and destination square first.';return;}
  if(name==='capture'){await action('capture');return;}
  if(name==='manual-edges'){edgePoints=[];await action('manual-edges',{frame_id:shownFrame});return;}
  if(name==='auto-edges'){await action('auto-edges');return;}
  if(name==='ports'){await action('ports');return;}
  if(name==='edit-home'){openHomeDialog();return;}
  if(name==='edit-servo'){openServoDialog();return;}
  if(name==='save-geometry'){const values={};document.querySelectorAll('[data-geometry]').forEach(i=>values[i.dataset.geometry]=i.value);action('save-geometry',{values,calibration_confirmed:$('calibrationConfirmed').checked});return;}
  if(name==='jog-minus'||name==='jog-plus'){action('jog',{channel:Number($('jogAxis').value.slice(2,3)),direction:name==='jog-plus'?1:-1});return;}
  if(name==='maximize-arm'){ $('armPreview').requestFullscreen?.();return; }
  if(name==='settings'){saveSettings();return;}
  if(name==='new'){action(name);return;}
  action(name);
}));
$('terminalForm').addEventListener('submit',e=>{e.preventDefault();const input=$('terminalInput'),v=input.value.trim();if(v){command(v);input.value='';input.focus();}});
$('terminalFilter').addEventListener('change',renderTerminal);
$('clearTerminal').addEventListener('click',()=>{terminalLines=[];renderTerminal();});
for(const id of ['skill','thinkMs']) $(id).addEventListener('change',()=>action('engine-settings',{skill:Number($('skill').value),think_ms:Number($('thinkMs').value)}));
$('calibrationConfirmed').addEventListener('change',()=>action('calibration-confirmed',{value:$('calibrationConfirmed').checked}));
$('edgeCanvas').addEventListener('click',async e=>{if(!edgeSelecting)return;const rect=$('visionFrame').getBoundingClientRect();const point=[Math.round((e.clientX-rect.left)/rect.width*$('visionFrame').naturalWidth),Math.round((e.clientY-rect.top)/rect.height*$('visionFrame').naturalHeight)];edgePoints.push(point);drawEdgePoints();if(edgePoints.length===4){edgeSelecting=false;$('visionFrameWrap').classList.remove('selecting');try{const result=await api('/api/corners',{frame_id:shownFrame,corners:edgePoints});$('edgeStatus').textContent=result.message||'Board edges saved; capturing starting baseline.';updateFrame(shownFrame,true);}catch(err){$('edgeStatus').textContent=err.message;await api('/api/edge-lock',{release:true}).catch(()=>{});}}});
function drawEdgePoints(){const c=$('edgeCanvas'),im=$('visionFrame'),rect=im.getBoundingClientRect(),cr=c.getBoundingClientRect();if(!rect.width||!rect.height)return;c.width=c.clientWidth;c.height=c.clientHeight;const ctx=c.getContext('2d');ctx.clearRect(0,0,c.width,c.height);edgePoints.forEach((p,i)=>{const x=rect.left-cr.left+p[0]/im.naturalWidth*rect.width,y=rect.top-cr.top+p[1]/im.naturalHeight*rect.height;ctx.fillStyle='#E6B65C';ctx.beginPath();ctx.arc(x,y,6,0,Math.PI*2);ctx.fill();ctx.fillStyle='white';ctx.fillText(String(i+1),x+8,y-6);});}
$('visionFrame').addEventListener('load',()=>{$('visionFrameWrap').classList.add('has-frame');if(edgeSelecting)drawEdgePoints();});

function openHomeDialog(){const dlg=$('editDialog'),body=$('dialogBody');$('dialogTitle').textContent='تعديل HOME';body.replaceChildren();$('dialogStatus').textContent='';$('dialogCurrent').hidden=false;const fields=[];for(let i=0;i<6;i++){const label=document.createElement('label');label.className='field';label.textContent=`CH${i}`;const input=document.createElement('input');input.type='number';input.step='0.1';input.value=state.arm_config.axes[i].home;label.append(input);body.append(label);fields.push(input);}body.className='geometry-grid';$('dialogCurrent').onclick=()=>fields.forEach((x,i)=>x.value=currentAngles[i]??state.arm_config.axes[i].home);$('dialogSave').onclick=async()=>{const values=fields.map(x=>x.value);const result=await api('/api/action',{action:'save-home',values});$('dialogStatus').textContent=result.message||'HOME saved.';if(result.saved)dlg.close();};dlg.showModal();}
function openServoDialog(){const dlg=$('editDialog'),body=$('dialogBody');$('dialogTitle').textContent='معايرة السيرفوهات وحدود الحركة';body.replaceChildren();$('dialogStatus').textContent='الزوايا والحدود بالدرجات، والنبضات بالميكروثانية.';body.className='servo-grid';const rows=[];for(let i=0;i<6;i++){const name=document.createElement('strong');name.textContent=`CH${i}`;body.append(name);const row={};for(let j=0;j<servoKeys.length;j++){const label=document.createElement('label');label.textContent=servoLabels[j];const input=document.createElement('input');input.type='number';input.step='any';input.value=state.arm_config.axes[i][servoKeys[j]]??0;label.append(input);body.append(label);row[servoKeys[j]]=input;}rows.push(row);} $('dialogCurrent').hidden=true;$('dialogSave').onclick=async()=>{const axes=rows.map(row=>Object.fromEntries(Object.entries(row).map(([k,v])=>[k,v.value])));const result=await api('/api/action',{action:'save-servos',axes,calibration_confirmed:$('calibrationConfirmed').checked});$('dialogStatus').textContent=result.message||'Saved';if(result.saved)dlg.close();};dlg.showModal();}

terminalLines.push({source:'System',text:'[System] Unified terminal ready. Type help for command syntax.'});renderTerminal();
window.addEventListener('resize',fitChessBoard);
refreshState();refreshLogs();
