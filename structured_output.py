"""Remove a single validated Markdown fence only for explicitly structured answers."""
import csv
import io
import json
import re


LIMIT=512*1024
FENCE=re.compile(r'\A[ \t\r\n]*(?P<marks>`{3,}|~{3,})(?P<lang>[a-zA-Z0-9_-]*)[ \t]*\r?\n'
                 r'(?P<body>[\s\S]*?)\r?\n(?P=marks)[ \t\r\n]*\Z')
FORMAT=re.compile(r'\b(?:return|output|emit|respond|give|produce|provide|reply|serialize|export)\s+'
                  r'(?:(?:as|in|exactly|only|one|a|an|single|raw|bare|valid|compact|plain|strict|the)\s+)*'
                  r'(json|csv|tsv)\b|\b(json|csv|tsv)\s+only\b',re.I)
NO_MARKDOWN=re.compile(r"\b(?:no|without|omit|avoid|do not (?:use|include|wrap(?: it)? in)|don't (?:use|include))\s+(?:any |a )?(?:markdown(?: code)?(?: fences?| blocks?)?|(?:code )?(?:fences?|blocks?))",re.I)
MARKDOWN=re.compile(r'\b(?:markdown|code blocks?|(?:code )?fences?|backticks?)\b',re.I)
BLANK_LINE=re.compile(rb'\r?\n\r?\n')


def requested_format(payload):
    if payload.get('n',1)!=1 or payload.get('logprobs'):
        return None
    api_format=payload.get('response_format')
    if isinstance(api_format,dict) and api_format.get('type') in ('json_object','json_schema'):
        return 'json'
    for msg in reversed(payload.get('messages') or ()):
        if not isinstance(msg,dict) or msg.get('role')!='user':continue
        content=msg.get('content')
        if isinstance(content,list):
            content='\n'.join(p['text'] for p in content if isinstance(p,dict) and p.get('type')=='text' and isinstance(p.get('text'),str))
        if not isinstance(content,str):return None
        # Ignore literal code samples and explicitly requested Markdown. For uncertain
        # intent, preserve the original. The application still accepts all user prompts.
        request=re.sub(r'(?ms)^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?^[ \t]*\1[ \t]*$', '', content)
        if MARKDOWN.search(NO_MARKDOWN.sub('',request)):return None
        matches={a.lower() or b.lower() for a,b in FORMAT.findall(request)}
        return next(iter(matches)) if len(matches)==1 else None
    return None


def unwrap(text,fmt):
    if not isinstance(text,str) or len(text)>LIMIT:return None
    m=FENCE.fullmatch(text)
    if not m or m['lang'].lower() not in ('',fmt):return None
    body=m['body']
    try:
        if fmt=='json':
            def reject(value):raise ValueError('non-finite number')
            json.loads(body,parse_constant=reject)
        elif fmt in ('csv','tsv'):
            rows=csv.reader(io.StringIO(body,newline=''),delimiter=',' if fmt=='csv' else '\t',strict=True)
            first=next(rows,None)
            if not first or any(len(row)!=len(first) for row in rows):return None
        else:return None
    except (ValueError,csv.Error,RecursionError):return None
    return m


def completion(data,fmt):
    if not fmt:return data
    try:
        obj=json.loads(data);choices=obj['choices']
        if len(choices)!=1 or choices[0].get('finish_reason')!='stop':return data
        msg=choices[0]['message']
        if any(msg.get(k) for k in ('tool_calls','function_call','refusal')):return data
        match=unwrap(msg.get('content'),fmt)
        if match:
            msg['content']=match['body']
            return json.dumps(obj,ensure_ascii=False,separators=(',',':')).encode()
    except (ValueError,TypeError,KeyError,IndexError,AttributeError,RecursionError):pass
    return data


def content_frame(frame):
    lines=frame.splitlines()
    if len(lines)!=2 or lines[1] or not lines[0].startswith(b'data:'):return None
    try:
        obj=json.loads(lines[0][5:]);choices=obj['choices']
        if len(choices)!=1 or choices[0].get('index',0)!=0:return None
        delta=choices[0]['delta']
        if any(delta.get(k) for k in ('tool_calls','function_call','refusal')):return None
        text=delta.get('content') or ''
        if isinstance(text,str):return obj,text,choices[0].get('finish_reason')
    except (ValueError,TypeError,KeyError,IndexError,AttributeError,RecursionError):pass
    return None


async def stream(chunks,fmt):
    """Pass through immediately once bare text is known. Hold only a possible structured fence."""
    pending=b''; held=[]; size=0; prefix=''; opener=False; passthrough=False
    try:
        async for chunk in chunks:
            if passthrough:
                yield chunk
                continue
            pending+=chunk
            while pending:
                boundary=BLANK_LINE.search(pending)
                if not boundary and len(pending)+size<=LIMIT:break
                end=boundary.end() if boundary else len(pending)
                frame,pending=pending[:end],pending[end:]
                parsed=content_frame(frame) if size+len(frame)<=LIMIT else None
                if parsed and not held and not parsed[1] and not parsed[2]:
                    yield frame
                    continue
                held.append((frame,parsed));size+=len(frame)
                match=None; finish=None; possible=False
                if parsed and size<=LIMIT:
                    _,text,finish=parsed
                    if not opener:
                        prefix=(prefix+text).lstrip(' \t\r\n')[:3]
                        opener=prefix in ('```','~~~')
                    possible=opener or any(s.startswith(prefix) for s in ('```','~~~'))
                    if possible and not finish:continue
                    if possible and finish=='stop':
                        match=unwrap(''.join(item[1][1] for item in held),fmt)
                pos=0
                for original,event in held:
                    if match and event[1]:
                        left,right=match.span('body')
                        obj,text,_=event
                        kept=text[max(0,left-pos):max(0,right-pos)]
                        pos+=len(text)
                        if kept!=text:
                            obj['choices'][0]['delta']['content']=kept
                            nl=b'\r\n' if original.endswith(b'\r\n\r\n') else b'\n'
                            original=b'data: '+json.dumps(obj,ensure_ascii=False,separators=(',',':')).encode()+nl+nl
                    yield original
                held.clear();passthrough=True
                if pending:yield pending
                pending=b''
                break
        for frame,_ in held:yield frame
        if pending:yield pending
    finally:
        await chunks.aclose()
