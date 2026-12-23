document.addEventListener('DOMContentLoaded', () => {
    const wrapper = document.getElementById('yard-chatbot-wrapper');
    const toggleBtn = document.getElementById('chatbot-toggle-btn');
    const windowEl = document.getElementById('chatbot-window');
    const closeBtn = document.getElementById('chatbot-close');
    const inputEl = document.getElementById('chatbot-input');
    const sendBtn = document.getElementById('chatbot-send');
    const messagesEl = document.getElementById('chatbot-messages');
    const tooltipEl = document.getElementById('yai-tooltip');
    const tooltipCloseBtn = document.getElementById('yai-tooltip-close');
    const dragHintEl = document.getElementById('yai-drag-hint');
    const marqueeEl = document.getElementById('made-by-marquee');
    const navEl = document.getElementById('mainNav');
    const navToggle = document.getElementById('navToggle');
    const mobileNavToggle = document.getElementById('mobileNavToggle');

    if (!wrapper || !toggleBtn || !windowEl || !closeBtn || !inputEl || !sendBtn || !messagesEl) {
        return;
    }

    const POSITION_KEY = 'yaiFloatingPositionV2';
    const DRAG_HINT_KEY = 'yaiDragHintSeenV1';
    const WELCOME_SESSION_KEY = 'yaiWelcomeDismissedV1';
    const WELCOME_HIDE_MS = 12000;
    const DRAG_THRESHOLD_PX = 6;
    const EDGE_GAP = 12;
    const WINDOW_GAP = 14;

    let activePointerId = null;
    let dragStartX = 0;
    let dragStartY = 0;
    let dragStartLeft = 0;
    let dragStartTop = 0;
    let didDrag = false;
    let suppressNextClick = false;
    let welcomeTimer = null;
    let resizeTimer = null;

    function clamp(value, min, max) {
        return Math.min(Math.max(value, min), max);
    }

    function getMarqueeHeight() {
        if (!marqueeEl) return 0;
        const style = window.getComputedStyle(marqueeEl);
        if (style.display === 'none' || style.visibility === 'hidden') return 0;
        const rect = marqueeEl.getBoundingClientRect();
        return Math.max(0, rect.height || 0);
    }

    function getSafeLeftBoundary() {
        if (window.innerWidth <= 1023 || !navEl) return EDGE_GAP;
        const rect = navEl.getBoundingClientRect();
        if (rect.width <= 0 || rect.right <= 0) return EDGE_GAP;
        return Math.max(EDGE_GAP, Math.round(rect.right + EDGE_GAP));
    }

    function getSafeBounds() {
        const width = wrapper.offsetWidth || toggleBtn.offsetWidth || 65;
        const height = wrapper.offsetHeight || toggleBtn.offsetHeight || 65;
        const minX = getSafeLeftBoundary();
        const minY = EDGE_GAP;
        const reservedBottom = getMarqueeHeight() + EDGE_GAP;
        const maxX = Math.max(minX, window.innerWidth - width - EDGE_GAP);
        const maxY = Math.max(minY, window.innerHeight - height - reservedBottom);
        return { minX, minY, maxX, maxY };
    }

    function updateAnchorDirection() {
        const rect = toggleBtn.getBoundingClientRect();
        const centerX = rect.left + rect.width / 2;
        wrapper.classList.toggle('yai-anchor-left', centerX < window.innerWidth / 2);
    }

    function savePosition(left, top) {
        try {
            localStorage.setItem(POSITION_KEY, JSON.stringify({
                left: Math.round(left),
                top: Math.round(top),
                viewportWidth: window.innerWidth,
                viewportHeight: window.innerHeight
            }));
        } catch (_) {
            // Local storage can be unavailable in strict/private browser modes.
        }
    }

    function setWrapperPosition(left, top, shouldSave = false) {
        const bounds = getSafeBounds();
        const nextLeft = clamp(Number(left) || 0, bounds.minX, bounds.maxX);
        const nextTop = clamp(Number(top) || 0, bounds.minY, bounds.maxY);

        wrapper.style.left = `${Math.round(nextLeft)}px`;
        wrapper.style.top = `${Math.round(nextTop)}px`;
        wrapper.style.right = 'auto';
        wrapper.style.bottom = 'auto';

        updateAnchorDirection();
        if (isChatOpen()) positionChatWindow();
        if (shouldSave) savePosition(nextLeft, nextTop);
    }

    function placeAtDefaultPosition() {
        const bounds = getSafeBounds();
        setWrapperPosition(bounds.maxX, bounds.maxY, false);
    }

    function restoreSavedPosition() {
        let restored = false;
        try {
            const saved = JSON.parse(localStorage.getItem(POSITION_KEY) || 'null');
            if (saved && Number.isFinite(Number(saved.left)) && Number.isFinite(Number(saved.top))) {
                setWrapperPosition(Number(saved.left), Number(saved.top), false);
                restored = true;
            }
        } catch (_) {
            restored = false;
        }
        if (!restored) placeAtDefaultPosition();
    }

    function dismissWelcome(rememberForSession = true) {
        if (welcomeTimer) {
            clearTimeout(welcomeTimer);
            welcomeTimer = null;
        }
        if (tooltipEl) {
            tooltipEl.classList.add('yai-tooltip-hidden');
            tooltipEl.setAttribute('aria-hidden', 'true');
        }
        wrapper.classList.add('yai-welcome-dismissed');
        if (rememberForSession) {
            try { sessionStorage.setItem(WELCOME_SESSION_KEY, '1'); } catch (_) {}
        }
    }

    function initializeWelcome() {
        let dismissedThisSession = false;
        try { dismissedThisSession = sessionStorage.getItem(WELCOME_SESSION_KEY) === '1'; } catch (_) {}

        if (dismissedThisSession) {
            dismissWelcome(false);
            return;
        }

        if (tooltipEl) {
            tooltipEl.classList.remove('yai-tooltip-hidden');
            tooltipEl.setAttribute('aria-hidden', 'false');
        }
        wrapper.classList.remove('yai-welcome-dismissed');

        let dragHintSeen = false;
        try { dragHintSeen = localStorage.getItem(DRAG_HINT_KEY) === '1'; } catch (_) {}
        if (dragHintEl) {
            dragHintEl.hidden = dragHintSeen;
            if (!dragHintSeen) {
                try { localStorage.setItem(DRAG_HINT_KEY, '1'); } catch (_) {}
            }
        }

        welcomeTimer = window.setTimeout(() => dismissWelcome(true), WELCOME_HIDE_MS);
    }

    function isChatOpen() {
        return windowEl.style.display === 'flex' || windowEl.classList.contains('yai-chat-open');
    }

    function positionChatWindow() {
        if (!isChatOpen() || windowEl.classList.contains('yai-expanded')) return;

        const marqueeHeight = getMarqueeHeight();
        const buttonRect = toggleBtn.getBoundingClientRect();
        const viewportRight = window.innerWidth - EDGE_GAP;
        const viewportBottom = window.innerHeight - marqueeHeight - EDGE_GAP;
        const minLeft = getSafeLeftBoundary();

        // Let CSS determine the responsive width/height before measuring it.
        windowEl.style.left = '0px';
        windowEl.style.top = '0px';
        windowEl.style.right = 'auto';
        windowEl.style.bottom = 'auto';

        const winWidth = windowEl.offsetWidth;
        const winHeight = windowEl.offsetHeight;

        const maxLeft = Math.max(minLeft, viewportRight - winWidth);
        const maxTop = Math.max(EDGE_GAP, viewportBottom - winHeight);

        const roomAbove = buttonRect.top - EDGE_GAP;
        const roomBelow = viewportBottom - buttonRect.bottom;
        let openBelow = false;
        let top;

        if (roomAbove >= winHeight + WINDOW_GAP || roomAbove >= roomBelow) {
            top = buttonRect.top - WINDOW_GAP - winHeight;
        } else {
            openBelow = true;
            top = buttonRect.bottom + WINDOW_GAP;
        }
        top = clamp(top, EDGE_GAP, maxTop);

        let left = buttonRect.right - winWidth;
        let alignLeft = false;
        if (left < minLeft) {
            left = buttonRect.left;
            alignLeft = true;
        }
        left = clamp(left, minLeft, maxLeft);

        windowEl.style.left = `${Math.round(left)}px`;
        windowEl.style.top = `${Math.round(top)}px`;
        windowEl.style.transformOrigin = `${alignLeft ? 'left' : 'right'} ${openBelow ? 'top' : 'bottom'}`;
    }

    function openChat() {
        dismissWelcome(true);
        windowEl.style.display = 'flex';
        windowEl.classList.add('yai-chat-open');
        windowEl.setAttribute('aria-hidden', 'false');
        toggleBtn.setAttribute('aria-expanded', 'true');
        toggleBtn.setAttribute('aria-label', 'Close YAI Yard Assistant');
        wrapper.classList.add('yai-chat-is-open');
        requestAnimationFrame(() => {
            positionChatWindow();
            inputEl.focus();
        });
    }

    function closeChat() {
        windowEl.style.display = 'none';
        windowEl.classList.remove('yai-chat-open');
        windowEl.setAttribute('aria-hidden', 'true');
        toggleBtn.setAttribute('aria-expanded', 'false');
        toggleBtn.setAttribute('aria-label', 'Open YAI Yard Assistant');
        wrapper.classList.remove('yai-chat-is-open');
    }

    function toggleChat() {
        isChatOpen() ? closeChat() : openChat();
    }

    function finishPointerInteraction(event) {
        if (activePointerId === null || event.pointerId !== activePointerId) return;

        const pointerId = activePointerId;
        const wasDrag = didDrag;
        activePointerId = null;
        didDrag = false;

        if (wasDrag) {
            const rect = wrapper.getBoundingClientRect();
            setWrapperPosition(rect.left, rect.top, true);
            suppressNextClick = true;
            window.setTimeout(() => { suppressNextClick = false; }, 350);
        }

        wrapper.classList.remove('yai-dragging');
        try { toggleBtn.releasePointerCapture(pointerId); } catch (_) {}
    }

    toggleBtn.addEventListener('pointerdown', (event) => {
        if (event.pointerType === 'mouse' && event.button !== 0) return;

        const rect = wrapper.getBoundingClientRect();
        activePointerId = event.pointerId;
        dragStartX = event.clientX;
        dragStartY = event.clientY;
        dragStartLeft = rect.left;
        dragStartTop = rect.top;
        didDrag = false;

        try { toggleBtn.setPointerCapture(event.pointerId); } catch (_) {}
    });

    toggleBtn.addEventListener('pointermove', (event) => {
        if (activePointerId === null || event.pointerId !== activePointerId) return;

        const dx = event.clientX - dragStartX;
        const dy = event.clientY - dragStartY;

        if (!didDrag && Math.hypot(dx, dy) >= DRAG_THRESHOLD_PX) {
            didDrag = true;
            wrapper.classList.add('yai-dragging');
            dismissWelcome(true);
        }

        if (!didDrag) return;
        event.preventDefault();
        setWrapperPosition(dragStartLeft + dx, dragStartTop + dy, false);
    });

    toggleBtn.addEventListener('pointerup', finishPointerInteraction);
    toggleBtn.addEventListener('pointercancel', finishPointerInteraction);
    toggleBtn.addEventListener('lostpointercapture', (event) => {
        if (activePointerId !== null && event.pointerId === activePointerId) {
            finishPointerInteraction(event);
        }
    });

    toggleBtn.addEventListener('click', (event) => {
        if (suppressNextClick) {
            event.preventDefault();
            event.stopPropagation();
            suppressNextClick = false;
            return;
        }
        toggleChat();
    });

    closeBtn.addEventListener('click', closeChat);

    if (tooltipCloseBtn) {
        tooltipCloseBtn.addEventListener('click', (event) => {
            event.preventDefault();
            event.stopPropagation();
            dismissWelcome(true);
        });
    }

    function appendMessage(text, sender) {
        const bubble = document.createElement('div');
        bubble.className = `chat-bubble chat-${sender}`;
        if (sender === 'user') bubble.textContent = text;
        else bubble.innerHTML = sanitizeYaiMarkup(text);
        messagesEl.appendChild(bubble);
        messagesEl.scrollTop = messagesEl.scrollHeight;
    }

    function sanitizeYaiMarkup(html) {
        const template = document.createElement('template');
        template.innerHTML = String(html || '');
        const allowed = new Set(['B','STRONG','EM','I','BR','P','DIV','SPAN','TABLE','THEAD','TBODY','TR','TH','TD','UL','OL','LI']);
        const walk = node => {
            [...node.children].forEach(el => {
                if (!allowed.has(el.tagName)) { el.replaceWith(document.createTextNode(el.textContent || '')); return; }
                [...el.attributes].forEach(attr => el.removeAttribute(attr.name));
                walk(el);
            });
        }; walk(template.content);
        return template.innerHTML;
    }
    let yaiContext = {};
    let yaiHistory = [];
    const yaiExpanded = document.getElementById('yai-expand');
    const yaiStatus = document.getElementById('yai-status');
    const yaiSafeStorage = {
       save() { try { sessionStorage.setItem('yaiHistoryV2', JSON.stringify(yaiHistory.slice(-20))); } catch (_) {} },
       load() { try { yaiHistory = JSON.parse(sessionStorage.getItem('yaiHistoryV2') || '[]'); if (!Array.isArray(yaiHistory)) yaiHistory=[]; } catch (_) { yaiHistory=[]; } }
    };
    function renderAnalysis(result, target) {
       if (!result || !Array.isArray(result.records)) return;
       if (result.source && yaiStatus) {
          const src=result.source;
          yaiStatus.textContent = typeof src === 'object' ? `Source: ${src.source || 'shared Yard snapshot'} · Updated: ${src.cached_at || 'time unavailable'}` : `Source: ${src}`;
       }
       if (!result.records.length) return;
       const frame=document.createElement('section'); frame.className='yai-analysis';
       const tools=document.createElement('div'); tools.className='yai-results-tools';
       const search=document.createElement('input'); search.type='search'; search.placeholder='Search results…'; search.setAttribute('aria-label','Search YAI results');
       const exportBtn=document.createElement('button'); exportBtn.textContent='Export CSV'; exportBtn.type='button';
       const copyBtn=document.createElement('button'); copyBtn.textContent='Copy'; copyBtn.type='button';
       const count=document.createElement('span'); count.className='yai-result-count';
       tools.append(search,exportBtn,copyBtn,count); frame.append(tools);
       const tableWrap=document.createElement('div'); tableWrap.className='yai-table-wrap';
       const table=document.createElement('table'); table.className='chat-data-table'; tableWrap.append(table); frame.append(tableWrap);
       const pager=document.createElement('div'); pager.className='yai-pager';
       const prev=document.createElement('button'); prev.textContent='‹ Previous';
       const next=document.createElement('button'); next.textContent='Next ›';
       const pageLabel=document.createElement('span'); pager.append(prev,pageLabel,next); frame.append(pager);
       const rows=result.records; const columns=['Batch','Customer','Bin','Status','Tons','Aging Days','Thickness','Type'];
       let page=0, sortCol='Aging Days', sortDesc=true;
       function filtered() { const q=search.value.toLowerCase(); const values=rows.filter(r => !q || columns.some(k => String(r[k]??'').toLowerCase().includes(q))); return values.sort((a,b) => { const va=a[sortCol]??'',vb=b[sortCol]??''; const cmp=typeof va==='number' && typeof vb==='number' ? va-vb : String(va).localeCompare(String(vb),undefined,{numeric:true}); return sortDesc?-cmp:cmp; }); }
       function draw() { const data=filtered(); const pages=Math.max(1,Math.ceil(data.length/15)); page=Math.min(page,pages-1);
          table.replaceChildren(); const head=document.createElement('thead'); const hr=document.createElement('tr');
          for(const key of columns){ const th=document.createElement('th'); const b=document.createElement('button'); b.type='button'; b.textContent=key+(sortCol===key?(sortDesc?' ↓':' ↑'):''); b.onclick=()=>{sortDesc=sortCol===key?!sortDesc:true;sortCol=key;draw();};th.append(b);hr.append(th); } head.append(hr); table.append(head);
          const body=document.createElement('tbody');for(const r of data.slice(page*15,(page+1)*15)){ const tr=document.createElement('tr');for(const key of columns){const td=document.createElement('td');td.textContent=String(r[key]??'');tr.append(td);}body.append(tr);}table.append(body);
          count.textContent=`${data.length} of ${result.summary?.count ?? data.length} records${result.truncated?' (limited)':''}`;
          pageLabel.textContent=`Page ${page+1} / ${pages}`;prev.disabled=page===0;next.disabled=page>=pages-1;
       }
       search.oninput=()=>{page=0;draw();};prev.onclick=()=>{page--;draw();};next.onclick=()=>{page++;draw();};
       function csvEscape(v) { const s=String(v??'');return '"'+s.replace(/"/g,'""')+'"'; }
       function exportData() { const data=filtered(), csv=[columns.map(csvEscape).join(','),...data.map(r=>columns.map(k=>csvEscape(r[k])).join(','))].join('\r\n');return csv; }
       exportBtn.onclick=()=>{ const blob=new Blob(['\ufeff'+exportData()],{type:'text/csv;charset=utf-8;'}); const url=URL.createObjectURL(blob);const a=document.createElement('a'); a.href=url;a.download='YAI_Yard_Results.csv';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);};
       copyBtn.onclick=()=>{if(navigator.clipboard) navigator.clipboard.writeText(exportData()).catch(()=>{});};
       draw(); target.append(frame);
       if(Array.isArray(result.suggestions) && result.suggestions.length){ const suggestions=document.createElement('div');suggestions.className='yai-followups';for(const prompt of result.suggestions){const b=document.createElement('button');b.type='button';b.textContent=prompt;b.addEventListener('click',()=>{inputEl.value=prompt;sendMessage();});suggestions.append(b);}target.append(suggestions);}
    }

    async function sendMessage() {
        const text = inputEl.value.trim();
        if (!text) return;

        appendMessage(text, 'user');
        inputEl.value = '';
        inputEl.disabled = true;
        sendBtn.disabled = true;

        // Show typing indicator.
        const typingId = 'typing-' + Date.now();
        const typingBubble = document.createElement('div');
        typingBubble.id = typingId;
        typingBubble.className = 'chat-bubble chat-bot';
        typingBubble.innerHTML = '<em>YAI is analyzing data...</em>';
        messagesEl.appendChild(typingBubble);
        messagesEl.scrollTop = messagesEl.scrollHeight;

        try {
            const res = await fetch('/api/chatbot/v2/ask', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ message: text, context: yaiContext })
            });
            const result = await res.json();

            const typingEl = document.getElementById(typingId);
            if (typingEl) typingEl.remove();
            appendMessage(result.reply || 'No response available.', 'bot');
            if (result.meta?.filters) yaiContext=result.meta.filters;
            yaiHistory.push({user:text, reply: result.reply || '', time:new Date().toISOString()});
            yaiSafeStorage.save();
            const last=messagesEl.lastElementChild;
            if(result.ok && last) renderAnalysis(result,last);
        } catch (error) {
            const typingEl = document.getElementById(typingId);
            if (typingEl) typingEl.remove();
            appendMessage("Sorry, I'm having trouble connecting to the database.", 'bot');
        } finally {
            inputEl.disabled = false;
            sendBtn.disabled = false;
            inputEl.focus();
        }
    }

    sendBtn.addEventListener('click', sendMessage);
    inputEl.addEventListener('keypress', (event) => {
        if (event.key === 'Enter') sendMessage();
    });

    function reClampAfterLayoutChange(save = false) {
        const rect = wrapper.getBoundingClientRect();
        setWrapperPosition(rect.left, rect.top, save);
    }

    window.addEventListener('resize', () => {
        clearTimeout(resizeTimer);
        resizeTimer = window.setTimeout(() => reClampAfterLayoutChange(true), 120);
    });

    if (navToggle) {
        navToggle.addEventListener('click', () => {
            window.setTimeout(() => reClampAfterLayoutChange(true), 380);
        });
    }

    if (mobileNavToggle) {
        mobileNavToggle.addEventListener('click', () => {
            window.setTimeout(() => reClampAfterLayoutChange(true), 360);
        });
    }

    if ('ResizeObserver' in window) {
        const observer = new ResizeObserver(() => {
            window.requestAnimationFrame(() => reClampAfterLayoutChange(false));
        });
        if (navEl) observer.observe(navEl);
        if (marqueeEl) observer.observe(marqueeEl);
    }

    document.getElementById('yai-new')?.addEventListener('click', () => { yaiContext={}; messagesEl.replaceChildren(); yaiStatus.textContent='New conversation'; });
    document.getElementById('yai-history')?.addEventListener('click', () => { yaiSafeStorage.load(); const latest=yaiHistory.slice(-8); const menu=document.createElement('div'); menu.className='yai-history-items'; latest.forEach(h => { const item=document.createElement('button');item.textContent=h.user; item.onclick=()=>{inputEl.value=h.user;menu.remove();inputEl.focus();};menu.append(item);}); if (!latest.length) menu.textContent='No recent conversations in this tab.';messagesEl.prepend(menu); });
    yaiExpanded?.addEventListener('click', () => { windowEl.classList.toggle('yai-expanded'); const expanded=windowEl.classList.contains('yai-expanded');yaiExpanded.textContent=expanded?'⊟':'⛶'; if (expanded) { windowEl.style.left='';windowEl.style.top=''; } else positionChatWindow(); });
    document.querySelectorAll('[data-yai-prompt]').forEach(button => button.addEventListener('click', () => {inputEl.value=button.dataset.yaiPrompt;sendMessage();}));
    document.querySelectorAll('[data-yai-category]').forEach(button => button.addEventListener('click', () => { document.querySelectorAll('[data-yai-category]').forEach(b=>b.classList.remove('yai-tab-selected'));button.classList.add('yai-tab-selected'); const category=button.dataset.yaiCategory; const samples={Ask:['Where is batch 2518990ACA?','Show FG in AC bay'],Analyze:['Show WIP older than 20 days','Top customers by weight'],Locate:['Show FG in EF bay','List material in AC bay'],Reports:['Show WIP in EF bay','Top customers by weight']};document.getElementById('yai-shortcuts')?.replaceChildren(...samples[category].map(s=>{const b=document.createElement('button');b.textContent=s;b.onclick=()=>{inputEl.value=s;sendMessage();};return b;})); }));
    const mic=document.getElementById('yai-mic');
    mic?.addEventListener('click',()=>{const SR=window.SpeechRecognition||window.webkitSpeechRecognition; if(!SR){if(yaiStatus)yaiStatus.textContent='Voice recognition is not available in this browser.';return;}if(!window.isSecureContext){if(yaiStatus)yaiStatus.textContent='Microphone access requires HTTPS or localhost.';return;}const rec=new SR();rec.lang='en-IN';rec.onresult=e=>{inputEl.value=e.results[0][0].transcript;inputEl.focus();};rec.onerror=()=>{if(yaiStatus)yaiStatus.textContent='Voice input was not completed.';};rec.start();});
    yaiSafeStorage.load();
    restoreSavedPosition();
    initializeWelcome();
    window.requestAnimationFrame(() => reClampAfterLayoutChange(false));
});
