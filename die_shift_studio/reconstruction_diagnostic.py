"""Report failed routing on the retained continuous diagnostic outline."""
import shapely


class DiagnosticFailure(ValueError):
    def __init__(self,message,frame,details=None):super().__init__(message);self.frame=frame;self.details=details or {}


def display(result,centers,states):
    if not result.get('hard_failures'):return result
    from .topology_routing import signature
    failed={tuple(ref) for ref,_ in result['hard_failures']}
    sources={};pieces=[]
    for source in result.get('pieces',()):
        ref=(source['layer'],source['index'])
        if ref not in failed or not source.get('connection_failed'):
            pieces.append(source)
            continue
        q=dict(source,diagnostic=True,valid=False)
        witness=q.get('failure_witness')
        if witness is None or witness.is_empty:witness=q.get('missing_region',q['regions']['A'])
        if not witness.is_empty:
            q['missing_region']=witness
            outline=witness.boundary
            if outline is not None:q['diagnostic_outline']=outline
        sources[ref]=q['source']
        pieces.append(q)
    overrides={}
    for layer,rows in result.get('replacements',{}).items():
        retained=[]
        for row in rows:
            ref=(layer,row['indices'][0]);native=sources.get(ref);geometry=row['geometry']
            if native is not None and (not geometry.is_valid or signature(native)!=signature(geometry)):
                retained.append(dict(row,geometry=native,nominal_outline_fallback=True))
            else:retained.append(row)
        overrides[layer]=retained
    return dict(result,pieces=pieces,replacements=overrides,diagnostic_only=True,failed_segments=[])


def markers(result,dbu):
    out=[]
    for ref,reason in result.get('hard_failures',()):
        parts=[q.get('missing_region',q['regions']['A']) for q in result.get('pieces',()) if (q['layer'],q['index'])==tuple(ref) and q.get('connection_failed')]
        shape=shapely.union_all(parts)
        if shape.is_empty:
            shape=shapely.union_all([r['geometry'] for r in result.get('replacements',{}).get(ref[0],()) if ref[1] in r['indices']])
            if result.get('diagnostic_only') and not shape.is_empty:
                # Keep a locator for a source-wide diagnostic with no local
                # witness, without outlining its successfully rebuilt copper.
                shape=shape.representative_point()
        if shape.is_empty:continue
        out.append(dict(layer=ref[0],layers=(ref[0],),refs=(tuple(ref),),kind='重构连接失败：'+reason,geometry=shape,connection_failure=True))
    return out
