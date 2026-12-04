import { appearanceAnimation } from '../interactable-editor/contract.mjs';
import { initialState, committedState, stateAppearance } from '../interactable-editor/simulator.mjs';

// Compile frozen appearance snapshots using the editor's existing state rules.
// Events remain an explicit preview schedule; this does not execute behavior.
export function importedStates(object) {
  if(object.visual.float)throw new Error('此物件启用了持续浮动；当前联合约定尚不能核对连续位移，未静默导入成固定外观。');
  const entries=[];
  const transitions=[];
  function add(id,name,state,feedback=[]){
    const a=stateAppearance(object,state);
    const appearance = {id,name,asset:a.assetId||object.visual.assetId,clip:appearanceAnimation(a,object.visual),
      visible:(a.visible??object.visual.visible)&&!(state.completed&&object.completion!=='remain'),
      tint:a.tint||object.visual.tint};
    entries.push(appearance);
    for (const step of feedback) {
      if (step.type === 'play_animation' && step.importedTransition) {
        transitions.push({...appearance,id:'transition_'+transitions.length,name:'过渡 · '+name,clip:step.animation});
      }
    }
  }
  let state=initialState(object);
  if(object.behavior.kind==='toggle'){
    for(let i=0;i<2;i++)add(`state_${i}`,object.behavior.states[i].name,{...state,toggleState:!!i},object.behavior.states[i].feedback);
  }else{
    add('state_0','初始外观',state);
    if(object.behavior.kind==='sequence'){
      for(const [i,entry] of object.behavior.entries.entries()){
        state=committedState(object,state);add(`state_${i+1}`,entry.name,state,entry.feedback);
      }
    }else if(object.behavior.kind==='pickup'||!object.behavior.repeat){
      add('state_1','交互完成后',committedState(object,state));
    }
  }
  entries.push(...transitions);
  if(entries.length>16)throw new Error('此物件的状态和过渡合计超过联合预览的 16 项上限。');
  return {entries,initial:object.behavior.kind==='toggle'&&object.behavior.initialToggle?'state_1':'state_0',
    rendering:{width:object.visual.width,height:object.visual.height,offset:{...object.visual.offset},scale:object.visual.scale,flip_x:object.visual.flipH,flip_y:object.visual.flipV}};
}
