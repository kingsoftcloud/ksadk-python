// Replay actual network-produced presentation frames with observable pause points.
import {createServer} from 'node:http';
import {readFileSync} from 'node:fs';
import { sessionEvents, sseFrame } from './r85-network-events.mjs';
const input = process.env.R85_CONVERSATION_ITEMS;
const events = sessionEvents(input);
const frames = JSON.parse(readFileSync(input, 'utf8'));
const tool = frames.findIndex(f => f.conversationItem.kind === 'tool_call' && f.conversationItem.nativeRef.parentScopeId && f.conversationItem.payload.executionStatus === 'running' && f.conversationItem.payload.tool);
const child = frames.findIndex(f => f.conversationItem.kind === 'agent' && f.conversationItem.payload.status === 'completed');
if (tool < 0 || child <= tool) throw Error('Real network frames lack required tool/child pause points');
const stops = [tool, child].map(index => events.findIndex(event => event.seq === frames[index].seq) + 1);
if (!stops[0] || stops[1] <= stops[0]) throw Error('Pause points missing from canonical event sequence');
stops.push(events.length);
let active;
createServer((req,res) => {
  res.setHeader('Access-Control-Allow-Origin','*');
  res.setHeader('Access-Control-Allow-Headers','*');
  if (req.method === 'OPTIONS') {res.end();return;}
  if (req.url === '/stream') {
    if (active) {res.writeHead(409);res.end();return;}
    res.writeHead(200, {'Content-Type':'text/event-stream','Cache-Control':'no-cache'});
    active = {res,index:0,stage:0};
    res.on("close", () => {if (active?.res === res) active=null;});
    advance();
  } else if (req.url === '/advance') {
    advance();res.end('ok');
  } else {res.end('ready');}
}).listen(Number(process.env.R85_STREAM_PORT || 4196),'127.0.0.1');
function advance() {
  if (!active) return;
  const end = stops[active.stage++];
  for (;active.index<end;active.index++) {
    active.res.write(sseFrame(events[active.index]));
  }
  if (end === events.length) {active.res.end();active=null;}
}
