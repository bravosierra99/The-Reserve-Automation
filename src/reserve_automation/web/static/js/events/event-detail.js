/**
 * Event detail / participation page component (window.eventDetailApp).
 *
 * Extracted from templates/event_detail.html (July 2026) so the join /
 * session / add-bottle logic gets vitest unit coverage
 * (tests/js/event-detail.test.js). Attached as a WHOLE factory per the repo's
 * extraction convention so Alpine receives exactly the object the inline
 * script used to build.
 *
 * The event id is passed by the template markup:
 *   x-data="eventDetailApp('{{ event_id }}')"
 * so no Jinja values live in this file.
 *
 * Runtime dependencies (page-provided, not imported here):
 *   - QRCode global from the qrcodejs CDN script (loaded by the template);
 *     only touched inside the showQRModal $watch callback.
 *   - Alpine magics this.$watch / this.$refs (init only).
 */

// #CLAUDE_REQ: State keys and method names here MUST match the Alpine bindings
//              in templates/event_detail.html (x-data="eventDetailApp(...)").
//              Rename in both places or the page silently loses functionality.
// #CLAUDE_REQ: Endpoints must match web/routes/events.py and
//              web/routes/bottles/extraction.py:
//              GET  /api/v1/me                        (health.py — display_name prefill)
//              GET  /api/v1/events/{id}               (blind bottles redacted pre-reveal)
//              POST /api/v1/events/{id}/join          -> {participant_id, participant_name, event_id}
//                   and sets the participant_sessions cookie (httponly=False,
//                   URL-encoded JSON keyed by event_id) that
//                   checkParticipantSession() parses.
//              GET  /api/v1/bottles/search?q=&beverage_type=  -> {query, results}
//              POST /api/v1/events/{id}/bottles       -> {message, bottle:{bottle_name, blind_number,...}}
//              POST /api/v1/events/{id}/bottles/snap  (multipart 'file') -> SSE stream in the
//                   bottles/extraction.py extraction_stream format: {status, message},
//                   ending in {status:'complete', upload_id, bottles:[BottleMetadata]}
//                   or {status:'error', message}
//              POST /api/v1/events/{id}/bottles/temp  {bottle, upload_id, add_as_new}
//                   -> {status:'duplicate_found', duplicates:[{id, producer, name, year,...}]}
//                    | {status:'added', temporary, reused, message, bottle:{...}}

// Bottle fields the snap review form lets people fix (whiskey for now).
const SNAP_FIELDS = ['producer', 'name', 'age_statement', 'proof', 'year', 'batch_number'];

window.eventDetailApp = function eventDetailApp(eventId) {
    return {
        eventId: eventId,
        event: null,
        participantInfo: null,
        participantName: '',
        loading: true,
        error: null,
        joining: false,
        joined: false,
        showQRModal: false,
        eventUrl: '',
        addBottleQuery: '',
        addBottleResults: [],
        addBottleMessage: '',
        addBottleError: false,
        addingBottle: false,
        // Snap a bottle that isn't in the collection: '' | 'working' | 'review' | 'duplicates'
        snapStep: '',
        snapMessage: '',
        snapError: false,
        snapBottle: null,
        snapUploadId: null,
        snapDuplicates: [],
        snapPreview: null,
        snapSaving: false,

        async init() {
            this.eventUrl = window.location.origin + '/events/' + this.eventId;
            // Pre-fill participant name from auth identity
            try {
                const meResp = await fetch('/api/v1/me');
                if (meResp.ok) {
                    const me = await meResp.json();
                    if (me.display_name) this.participantName = me.display_name;
                }
            } catch (e) { /* ignore */ }
            await this.loadEvent();
            await this.checkParticipantSession();
            // Refresh every 5 seconds
            setInterval(() => this.loadEvent(), 5000);

            // Watch for QR modal and generate QR code
            this.$watch('showQRModal', (value) => {
                if (value) {
                    // Clear previous QR code
                    this.$refs.qrcode.innerHTML = '';
                    // Generate new QR code
                    setTimeout(() => {
                        // Larger QR code on mobile for easier scanning
                        const isMobile = window.innerWidth < 768;
                        const qrSize = isMobile ? 280 : 256;

                        new QRCode(this.$refs.qrcode, {
                            text: this.eventUrl,
                            width: qrSize,
                            height: qrSize,
                            colorDark: "#000000",
                            colorLight: "#ffffff",
                            correctLevel: QRCode.CorrectLevel.H
                        });
                    }, 100);
                }
            });
        },

        async loadEvent() {
            try {
                const response = await fetch(`/api/v1/events/${this.eventId}`);
                if (!response.ok) {
                    if (response.status === 404) {
                        this.error = 'Event not found';
                    } else {
                        throw new Error(`HTTP error! status: ${response.status}`);
                    }
                    this.loading = false;
                    return;
                }
                this.event = await response.json();
                this.loading = false;
            } catch (error) {
                console.error('Failed to load event:', error);
                this.error = 'Failed to load event';
                this.loading = false;
            }
        },

        async checkParticipantSession() {
            // Check if we have a participant sessions cookie (multi-event)
            const cookies = document.cookie.split(';').reduce((acc, cookie) => {
                const [key, value] = cookie.trim().split('=');
                acc[key] = value;
                return acc;
            }, {});

            if (cookies.participant_sessions) {
                try {
                    const allSessions = JSON.parse(decodeURIComponent(cookies.participant_sessions));

                    // Check if we have a session for this specific event
                    if (allSessions[this.eventId]) {
                        this.participantInfo = {
                            event_id: this.eventId,
                            participant_id: allSessions[this.eventId].participant_id,
                            participant_name: allSessions[this.eventId].participant_name
                        };
                        this.joined = true;
                    }
                } catch (e) {
                    console.error('Failed to parse participant sessions:', e);
                }
            }
        },

        async joinEvent() {
            if (!this.participantName.trim()) return;

            this.joining = true;
            try {
                const response = await fetch(`/api/v1/events/${this.eventId}/join`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ participant_name: this.participantName })
                });

                if (!response.ok) {
                    throw new Error('Failed to join event');
                }

                this.participantInfo = await response.json();
                this.joined = true;
                await this.loadEvent();
            } catch (error) {
                console.error('Failed to join event:', error);
                alert('Failed to join event: ' + error.message);
            } finally {
                this.joining = false;
            }
        },

        async searchBottlesToAdd() {
            this.addBottleMessage = '';
            if (!this.addBottleQuery || this.addBottleQuery.length < 2) {
                this.addBottleResults = [];
                return;
            }
            try {
                const url = `/api/v1/bottles/search?q=${encodeURIComponent(this.addBottleQuery)}&beverage_type=${this.event?.beverage_type || ''}`;
                const response = await fetch(url);
                if (response.ok) {
                    const data = await response.json();
                    // Hide bottles already in the event.
                    // #CLAUDE_REQ: Two different id fields meet here. Event bottles
                    //              carry both bottle_id and bottle_path (events.py
                    //              sets bottle_path = str(bottle_id) in the DB era);
                    //              search results (MatchCandidate) carry the DB id
                    //              ONLY in a field named bottle_path — there is no
                    //              bottle_id on search results. Key event bottles by
                    //              bottle_id with a bottle_path fallback (legacy rows)
                    //              and match against the result's bottle_path.
                    const inEvent = new Set((this.event?.bottles || []).map(b => b.bottle_id ?? b.bottle_path));
                    this.addBottleResults = (data.results || []).filter(r => !inEvent.has(r.bottle_path));
                }
            } catch (e) {
                console.error('Bottle search failed:', e);
            }
        },

        async addBottleToEvent(result) {
            this.addingBottle = true;
            this.addBottleMessage = '';
            this.addBottleError = false;
            try {
                const response = await fetch(`/api/v1/events/${this.eventId}/bottles`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    // #CLAUDE_REQ: NOT a typo — result.bottle_path holds the DB id
                    //              (search results have no bottle_id field), and the
                    //              endpoint's request field is named bottle_id.
                    body: JSON.stringify({ bottle_id: result.bottle_path })
                });
                const data = await response.json();
                if (!response.ok) {
                    throw new Error(data.detail || 'Failed to add bottle');
                }
                this.addBottleMessage = data.bottle.blind_number
                    ? `Added as Bottle #${data.bottle.blind_number}`
                    : `Added ${data.bottle.bottle_name}`;
                this.addBottleQuery = '';
                this.addBottleResults = [];
                await this.loadEvent();
            } catch (e) {
                this.addBottleError = true;
                this.addBottleMessage = e.message;
            } finally {
                this.addingBottle = false;
            }
        },

        // ── Results so far ────────────────────────────────────────────────
        showResultsSoFar() {
            return !!this.event && this.event.event_type !== 'cocktail' && this.event.status === 'open';
        },

        // ── Snap a bottle that isn't in the collection ────────────────────
        canSnap() {
            return !!this.event
                && this.event.event_type !== 'cocktail'
                && this.event.status !== 'closed'
                && this.event.beverage_type === 'whiskey';
        },

        openSnapPicker() {
            this.$refs.snapInput.click();
        },

        async snapFileSelected(e) {
            const file = e.target.files && e.target.files[0];
            e.target.value = '';  // picking the same photo again must fire change
            if (file) await this.startSnap(file);
        },

        async startSnap(file) {
            this.resetSnap();
            this.addBottleMessage = '';
            this.snapStep = 'working';
            this.snapMessage = 'Uploading photo...';
            if (window.URL && URL.createObjectURL) this.snapPreview = URL.createObjectURL(file);

            const formData = new FormData();
            formData.append('file', file);
            try {
                // Streamed: the label model can take a minute or more, longer than
                // the proxy lets a silent request live; the server sends heartbeats.
                const response = await fetch(`/api/v1/events/${this.eventId}/bottles/snap`, {
                    method: 'POST',
                    body: formData,
                    redirect: 'manual',
                });
                if (response.status === 401 || response.type === 'opaqueredirect') {
                    throw new Error('Your login has expired. Reload the page and try again.');
                }
                if (!response.ok) {
                    let detail = `Server error ${response.status}`;
                    try { const err = await response.json(); detail = err.detail || detail; } catch (_) {}
                    throw new Error(detail);
                }
                const result = await this.readEventStream(response, (event) => {
                    if (event.message) this.snapMessage = event.message;
                });
                if (!result) throw new Error('The label reader stopped without an answer. Try again.');
                if (result.status === 'error') throw new Error(result.message || 'Could not read the label');
                const extracted = (result.bottles && result.bottles[0]) || {};
                const bottle = { ...extracted };
                for (const f of SNAP_FIELDS) if (bottle[f] == null) bottle[f] = '';
                this.snapBottle = bottle;
                this.snapUploadId = result.upload_id || null;
                this.snapStep = 'review';
                this.snapMessage = '';
            } catch (e) {
                this.snapStep = '';
                this.snapError = true;
                this.snapMessage = e.message;
            }
        },

        // Read an SSE response; calls onEvent for each event and returns the
        // final one ('complete' or 'error'), or null if the stream just ended.
        async readEventStream(response, onEvent) {
            const reader = response.body.getReader();
            const decoder = new TextDecoder();
            let buffer = '';
            while (true) {
                const { done, value } = await reader.read();
                if (done) return null;
                buffer += decoder.decode(value, { stream: true });
                const parts = buffer.split('\n\n');
                buffer = parts.pop();
                for (const part of parts) {
                    const line = part.trim();
                    if (!line.startsWith('data: ')) continue;
                    let event;
                    try { event = JSON.parse(line.slice(6)); } catch (_) { continue; }
                    if (event.status === 'complete' || event.status === 'error') return event;
                    onEvent(event);
                }
            }
        },

        async addSnappedBottle(addAsNew = false) {
            if (!this.snapBottle) return;
            if (!String(this.snapBottle.producer || '').trim() || !String(this.snapBottle.name || '').trim()) {
                this.snapError = true;
                this.snapMessage = 'Producer and name are needed.';
                return;
            }
            // Blank inputs mean "unknown", not an empty string.
            const bottle = {};
            for (const [k, v] of Object.entries(this.snapBottle)) {
                bottle[k] = (typeof v === 'string' && v.trim() === '') ? null : v;
            }
            this.snapSaving = true;
            this.snapError = false;
            this.snapMessage = '';
            try {
                const response = await fetch(`/api/v1/events/${this.eventId}/bottles/temp`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ bottle, upload_id: this.snapUploadId, add_as_new: addAsNew }),
                });
                const data = await response.json();
                if (!response.ok) throw new Error(data.detail || 'Failed to add bottle');
                if (data.status === 'duplicate_found') {
                    this.snapDuplicates = data.duplicates || [];
                    this.snapStep = 'duplicates';
                    return;
                }
                this.addBottleError = false;
                this.addBottleMessage = data.bottle.blind_number
                    ? `Added as Bottle #${data.bottle.blind_number}`
                    : `Added ${data.bottle.bottle_name}`;
                if (data.reused && !data.temporary) this.addBottleMessage += ' (already in your collection)';
                this.resetSnap();
                await this.loadEvent();
            } catch (e) {
                this.snapError = true;
                this.snapMessage = e.message;
            } finally {
                this.snapSaving = false;
            }
        },

        // "That's the one": add the collection bottle the look-alike check found.
        async useExistingBottle(dup) {
            // addBottleToEvent takes a search result, whose bottle_path is the DB id.
            await this.addBottleToEvent({ bottle_path: String(dup.id) });
            this.resetSnap();
        },

        resetSnap() {
            if (this.snapPreview && window.URL && URL.revokeObjectURL) URL.revokeObjectURL(this.snapPreview);
            this.snapStep = '';
            this.snapMessage = '';
            this.snapError = false;
            this.snapBottle = null;
            this.snapUploadId = null;
            this.snapDuplicates = [];
            this.snapPreview = null;
            this.snapSaving = false;
        },

        isHost() {
            return this.participantInfo?.participant_name === this.event?.host_name;
        }
    };
};
