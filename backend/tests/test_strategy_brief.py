import json
from app.services.strategy_brief import build

def test_missing_research_does_not_fabricate_results(tmp_path):
 r=build(tmp_path/'missing');assert r['research'] is None and not r['automatic_activation']

def test_summary_selects_training_choice_not_highest_hindsight(tmp_path):
 a={'closed':40,'return_pct':2,'max_drawdown_pct':-4,'win_rate':45,'complete':True}
 ms=[{'month':f'2026-0{i+1}','return_pct':v} for i,v in enumerate([2,-1,-2,-3])]
 row={'key':'locked','label':'策略','hold':2,'normal':a,'stress':a,'months':ms,'positive_months':1}
 p=tmp_path/'r.json';p.write_text(json.dumps({'training_selection':'locked','generated_at':'now','rows':[dict(row,key='other',normal=dict(a,return_pct=90)),row]}))
 r=build(p);assert r['research']['key']=='locked' and r['research']['return_pct']==2
 assert r['research']['max_losing_months']==3 and not r['automatic_activation']
