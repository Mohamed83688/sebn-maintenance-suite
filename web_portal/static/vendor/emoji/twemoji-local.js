(function() {
    var EMOJI_MAP = {
        "\u23F3": "23f3",
        "\u2696": "2696",
        "\u2699": "2699",
        "\u26A0": "26a0",
        "\u2705": "2705",
        "\u270F": "270f",
        "\u2714": "2714",
        "\u2716": "2716",
        "\u274C": "274c",
        "\u2728": "2728",
        "\uD83C\uDF93": "1f393",
        "\uD83C\uDFC6": "1f3c6",
        "\uD83C\uDFD6": "1f3d6",
        "\uD83C\uDFED": "1f3ed",
        "\uD83C\uDFF7": "1f3f7",
        "\uD83D\uDC64": "1f464",
        "\uD83D\uDC65": "1f465",
        "\uD83D\uDCCA": "1f4ca",
        "\uD83D\uDCC5": "1f4c5",
        "\uD83D\uDCC8": "1f4c8",
        "\uD83D\uDCCB": "1f4cb",
        "\uD83D\uDCCC": "1f4cc",
        "\uD83D\uDCDD": "1f4dd",
        "\uD83D\uDD00": "1f500",
        "\uD83D\uDD04": "1f504",
        "\uD83D\uDD0D": "1f50d",
        "\uD83D\uDD12": "1f512",
        "\uD83D\uDD13": "1f513",
        "\uD83D\uDD17": "1f517",
        "\uD83D\uDD18": "1f518",
        "\uD83D\uDD27": "1f527",
        "\uD83D\uDDA8": "1f5a8",
        "\uD83D\uDE80": "1f680",
        "\uD83D\uDE97": "1f697",
        "\uD83D\uDEA8": "1f6a8",
        "\uD83D\uDEAA": "1f6aa",
        "\uD83D\uDED1": "1f6d1",
        "\uD83E\uDE7A": "1fa7a",
        "\uD83D\uDCA1": "1f4a1"
    };

    var keys = Object.keys(EMOJI_MAP).sort(function(a, b) { return b.length - a.length; });
    var escaped = keys.map(function(k) {
        return k.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    });
    var EMOJI_REGEX = new RegExp("(" + escaped.join("|") + ")\\uFE0F?", "g");

    var SKIP_TAGS = {
        SCRIPT: 1, STYLE: 1, TEXTAREA: 1, INPUT: 1, SELECT: 1,
        OPTION: 1, TITLE: 1, NOSCRIPT: 1, CODE: 1, PRE: 1, SVG: 1, CANVAS: 1
    };

    function getBaseUrl() {
        var base = window.__SEBN_EMOJI_BASE || "/static/vendor/emoji/svg/";
        return base.charAt(base.length - 1) === "/" ? base : (base + "/");
    }

    function shouldSkip(node) {
        var cur = node.parentNode;
        while (cur && cur.nodeType === 1) {
            if (SKIP_TAGS[cur.tagName]) return true;
            if (cur.classList && cur.classList.contains("no-twemoji")) return true;
            cur = cur.parentNode;
        }
        return false;
    }

    function replaceTextNode(textNode) {
        if (!textNode || textNode.nodeType !== 3) return;
        var text = textNode.nodeValue;
        if (!text || text.length === 0) return;
        EMOJI_REGEX.lastIndex = 0;
        if (!EMOJI_REGEX.test(text)) return;
        if (shouldSkip(textNode)) return;

        EMOJI_REGEX.lastIndex = 0;
        var frag = document.createDocumentFragment();
        var lastIdx = 0;
        var baseUrl = getBaseUrl();
        var match;
        while ((match = EMOJI_REGEX.exec(text)) !== null) {
            if (match.index > lastIdx) {
                frag.appendChild(document.createTextNode(text.slice(lastIdx, match.index)));
            }
            var raw = match[0];
            var baseEmoji = match[1];
            var code = EMOJI_MAP[baseEmoji];
            if (code) {
                var img = document.createElement("img");
                img.className = "sebn-emoji";
                img.setAttribute("draggable", "false");
                img.setAttribute("alt", raw);
                img.src = baseUrl + code + ".svg?v=15";
                frag.appendChild(img);
            } else {
                frag.appendChild(document.createTextNode(raw));
            }
            lastIdx = match.index + raw.length;
        }
        if (lastIdx < text.length) {
            frag.appendChild(document.createTextNode(text.slice(lastIdx)));
        }
        if (textNode.parentNode) {
            textNode.parentNode.replaceChild(frag, textNode);
        }
    }

    function scanElement(root) {
        if (!root) return;
        if (root.nodeType === 3) {
            replaceTextNode(root);
            return;
        }
        if (root.nodeType !== 1 || SKIP_TAGS[root.tagName]) return;
        var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null, false);
        var nodes = [];
        var n;
        while ((n = walker.nextNode())) {
            nodes.push(n);
        }
        for (var i = 0; i < nodes.length; i++) {
            replaceTextNode(nodes[i]);
        }
    }

    function init() {
        if (!document.body) return;
        scanElement(document.body);
        if (typeof MutationObserver !== "undefined") {
            var pending = [];
            var scheduled = false;
            var observer = new MutationObserver(function(mutations) {
                for (var i = 0; i < mutations.length; i++) {
                    var m = mutations[i];
                    for (var j = 0; j < m.addedNodes.length; j++) {
                        pending.push(m.addedNodes[j]);
                    }
                    if (m.type === "characterData" && m.target) {
                        pending.push(m.target);
                    }
                }
                if (!scheduled && pending.length) {
                    scheduled = true;
                    setTimeout(function() {
                        scheduled = false;
                        var batch = pending.splice(0, pending.length);
                        for (var k = 0; k < batch.length; k++) {
                            scanElement(batch[k]);
                        }
                    }, 30);
                }
            });
            observer.observe(document.body, { childList: true, subtree: true, characterData: true });
        }
    }

    window.sebnParseEmojis = scanElement;
    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
