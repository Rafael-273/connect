/* Browser journal. A live tab keeps its stream lock until it leaves the page. */
(function (root) {
    'use strict';
    class EditorJournal {
        constructor(scope) {
            this.scope = scope;
            this.sessionKey = `connect.editor-stream.${scope}`;
        }
        async open() {
            await this.openDatabase();
            let own;
            try { own = root.sessionStorage.getItem(this.sessionKey); } catch (_) {}
            const streams = await this.transaction('readonly', store => store.index('scope').getAllKeys(this.scope));
            const candidates = [...(streams.includes(own) ? [own] : []), ...streams.filter(id => id !== own), own].filter(Boolean);
            for (const id of candidates) {
                if (!root.navigator.locks && id !== own) continue;
                if (await this.claim(id)) {
                    this.id = id;
                    break;
                }
            }
            if (!this.id) {
                this.id = root.ConnectEditorPersistence.operationId();
                await this.claim(this.id);
            }
            try { root.sessionStorage.setItem(this.sessionKey, this.id); } catch (_) {}
            return this.transaction('readonly', store => store.get(this.id));
        }
        async openDatabase() {
            this.db = await new Promise((resolve, reject) => {
                const request = root.indexedDB.open('connect-editor', 1);
                request.onupgradeneeded = () => {
                    request.result.createObjectStore('streams', {keyPath:'id'}).createIndex('scope', 'scope');
                };
                request.onsuccess = () => resolve(request.result);
                request.onerror = () => reject(request.error);
                request.onblocked = () => reject(new Error('O armazenamento do editor está ocupado.'));
            });
        }
        async hasPending() {
            await this.openDatabase();
            try { return Boolean(await this.transaction('readonly', store => store.index('scope').count(this.scope))); }
            finally { this.db.close(); }
        }
        claim(id) {
            if (!root.navigator.locks) return Promise.resolve(true);
            return new Promise((resolve, reject) => {
                root.navigator.locks.request(`connect.editor-stream.${id}`, {ifAvailable:true}, lock => {
                    resolve(Boolean(lock));
                    if (lock) return new Promise(() => {});
                }).catch(reject);
            });
        }
        transaction(mode, action) {
            return new Promise((resolve, reject) => {
                const transaction = this.db.transaction('streams', mode);
                const request = action(transaction.objectStore('streams'));
                transaction.oncomplete = () => resolve(request.result);
                transaction.onabort = () => reject(transaction.error);
            });
        }
        save(version, operations, aliases = {}) {
            const record = {id:this.id, scope:this.scope, version, aliases, operations:operations.map(operation => {
                const {url, body, key, id, base, enqueuedAt, projection, dropValidation} = operation;
                const multipart = body instanceof FormData;
                return {url, body:multipart ? [...body.entries()] : body, multipart, key, id, base, enqueuedAt, projection, dropValidation};
            })};
            return this.transaction('readwrite', store => operations.length ? store.put(record) : store.delete(this.id));
        }
        static body(operation) {
            if (!operation.multipart) return operation.body;
            const form = new FormData();
            for (const [key, value] of operation.body) form.append(key, value);
            return form;
        }
    }
    root.ConnectEditorJournal = EditorJournal;
    if (typeof module !== 'undefined') module.exports = EditorJournal;
})(typeof window !== 'undefined' ? window : globalThis);
