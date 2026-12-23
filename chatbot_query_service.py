"""Deterministic read-only YAI analysis over existing locally cached Yard sheet.

This module never downloads a workbook, creates a DO, or updates stock.
"""
from __future__ import annotations
import re
from collections import Counter, defaultdict
from typing import Any


def _number(value):
    try: return float(str(value).replace(',','').strip())
    except (ValueError, TypeError): return 0.0


def _bay(bin_code):
    v = str(bin_code or '').upper().replace(' ', '')
    for p in ('CTLCD','CTLDE','BWPH','BWPG','EF','AC','DE','CD','CTL','BWP'):
        if v.startswith(p): return p[:3] if p.startswith(('CTL','BWP')) else p
    return ''


def _type(row, get):
    """Never default unknown materials to Plate as proof of their type."""
    material = str(get(row,'Material Number') or get(row,'Material')).upper()
    pk = str(get(row,'PK_Mat_batch')).upper()
    code = material.split('_')[0]
    if code in ('CS','CO','C') or re.search(r'(^|[_-])COIL($|[_-])', material+'_'+pk): return 'Coil'
    if code in ('PL','P') or re.search(r'(^|[_-])PLATE($|[_-])', material+'_'+pk): return 'Plate'
    return 'Unknown'


def analyze(rows: list[dict], filters: dict, get, source: dict | None = None) -> dict[str, Any]:
    """Inputs are validated planned filters; results are facts, never AI-generated."""
    selected=[]
    for r in rows:
        bin_code = get(r,'BinNo')
        bay = _bay(bin_code)
        if filters.get('scope','yard') == 'yard' and not bay: continue
        if filters.get('bay') and bay != filters['bay']: continue
        if filters.get('bin') and str(bin_code).upper().replace(' ','') != filters['bin'].upper().replace(' ',''): continue
        if filters.get('status') and str(get(r,'Status')).upper() != filters['status']: continue
        if filters.get('material_status') and filters['material_status'].casefold() not in str(get(r,'Material_Status')).casefold(): continue
        if filters.get('customer') and filters['customer'].casefold() not in str(get(r,'CustomerName')).casefold(): continue
        if filters.get('so') and filters['so'].casefold() not in (str(get(r,'SO_ITEM'))+' '+str(get(r,'SO No'))).casefold(): continue
        if filters.get('grade') and filters['grade'].casefold() not in str(get(r,'V_EXT_GRADE')).casefold(): continue
        if filters.get('age_gt') is not None and _number(get(r,'Aging Days')) <= filters['age_gt']: continue
        if filters.get('thickness_gt') is not None and _number(get(r,'V_THICKNESS')) <= filters['thickness_gt']: continue
        typ = _type(r,get)
        if filters.get('type') and typ != filters['type']: continue
        selected.append(r)
    count=len(selected)
    total=round(sum(_number(get(r,'Qty')) for r in selected),3)
    by_customer=defaultdict(lambda: [0,0.0]); by_bay=defaultdict(lambda:[0,0.0]); by_status=Counter()
    table=[]
    for r in selected:
        qty=_number(get(r,'Qty')); customer=get(r,'CustomerName') or 'Not recorded'; bay=_bay(get(r,'BinNo')) or 'Out of scope'
        by_customer[customer][0]+=1; by_customer[customer][1]+=qty
        by_bay[bay][0]+=1; by_bay[bay][1]+=qty
        by_status[get(r,'Status') or 'Blank']+=1
        table.append({
            'Batch':get(r,'Batch'), 'SO_ITEM':get(r,'SO_ITEM'),
            'Customer':customer, 'Bin':get(r,'BinNo'), 'Status':get(r,'Status'),
            'Material Status':get(r,'Material_Status'), 'Tons':round(qty,3),
            'Aging Days': _number(get(r,'Aging Days')),
            'Thickness':get(r,'V_THICKNESS'), 'Width':get(r,'V_WIDTH'),
            'Length':get(r,'V_LENGTH'), 'Type':_type(r,get)
        })
    table.sort(key=lambda x:x['Aging Days'],reverse=True)
    def ranked(d):
        return [{'name':k,'count':v[0],'tons':round(v[1],3)} for k,v in sorted(d.items(), key=lambda kv:-kv[1][1])]
    return {'kind':'inventory','total_rows':count,'total_tons':total,'by_customer':ranked(by_customer),
      'by_bay':ranked(by_bay),'by_status':dict(by_status),'records':table[:1500], 'truncated':count>1500,
      'filters':filters,'source':source or {}, 'unknown_type_count':sum(_type(r,get)=='Unknown' for r in selected)}
