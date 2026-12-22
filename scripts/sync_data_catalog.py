"""Build a credential-free research directory from a downloaded official OpenAPI."""
import json,re,sys
from pathlib import Path

def build(spec):
    result={}
    for path, methods in spec['paths'].items():
        if not path.startswith('/api/gateway/') or 'post' not in methods:continue
        op=methods['post'];api=op['operationId'];description=op.get('description','')
        params=[{'name':p['name'],'required':p.get('required',False),'description':p.get('description',''),
                 'type':p.get('schema',{}).get('type','string'),'enum':p.get('schema',{}).get('enum'),
                 'example':p.get('example',p.get('schema',{}).get('default','')),'format':p.get('x-format')}
                for p in op.get('parameters',[]) if p['name'] not in ('token','api')]
        fields={m[0]:m[1].strip() for m in re.findall(r'\|\s*`([^`]+)`\s*\|\s*`[^`]+`\s*\|\s*([^\n]+?)\s*\|',description) if m[0] not in ('token','api')}
        timing=re.search(r'更新节奏：([^\n]+)',description)
        result[api]={'api':api,'name':op.get('summary',api),'category':op.get('tags',['其他'])[0],
                     'params':params,'fields':fields,'timing':timing[1].strip() if timing else '以响应源时间为准',
                     'summary':description.split('\n')[0], 'doc':'https://liangmai.pro/docs#tag/'+op.get('tags',['其他'])[0]+'/POST'+path}
    return {'source':'https://liangmai.pro/docs','endpoints':result}
if __name__=='__main__':
    data=build(json.loads(Path(sys.argv[1]).read_text()))
    target=Path(__file__).resolve().parents[1]/'backend/app/liangmai/research_catalog.json'
    target.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n')
    print('Public research contracts:',len(data['endpoints']))
