/**
 * Draw one caption state on a page of the output size.
 *
 * @param {Object} state - {width, height, colors, font, fontSize, slots, bars?}
 *   bars fixes the bar heights; without it each bar is as tall as its content.
 *   overflow names each text that needs more than three lines or is wider than its bar,
 *   which includes a result id, and 'card' for a summary card that does not fit.
 * @returns {{top: number, bottom: number, overflow: string[]}}
 */
(state) => {
    document.documentElement.style.background = state.colors.bg;
    document.body.style.cssText = `margin:0;width:${state.width}px;height:${state.height}px;` +
        `position:relative;font-size:${state.fontSize}px`;
    document.body.style.fontFamily = state.font;

    const bar = (edge) => {
        const element = document.createElement('div');
        const height = state.bars ? `height:${state.bars[edge]}px;` : '';
        element.style.cssText = `position:absolute;left:0;right:0;${edge}:0;${height}` +
            `background:${state.colors.bg};color:${state.colors.text}`;
        return element;
    };
    const texts = [];
    const line = (parent, text, name) => {
        const element = document.createElement('div');
        element.style.cssText = 'padding:0.3em 0.8em;line-height:1.3;white-space:pre-line';
        element.textContent = text;
        parent.append(element);
        texts.push({ element, name });
    };
    const overflows = ({ element }) => {
        const style = getComputedStyle(element);
        const padding = parseFloat(style.paddingTop) + parseFloat(style.paddingBottom);
        const lines = Math.round((element.clientHeight - padding) / parseFloat(style.lineHeight));
        const cut = element.getBoundingClientRect().right > state.width;
        return lines > 3 || cut || element.scrollWidth > element.clientWidth;
    };

    const progress = (parent, step) => {
        const track = document.createElement('div');
        track.style.cssText = 'height:0.3em;margin:0 0.8em 0.4em;background:rgba(128,128,128,0.4)';
        const filled = document.createElement('div');
        filled.style.cssText = `height:100%;width:${100 * step.number / step.total}%;` +
            `background:${state.colors.accent}`;
        track.append(filled);
        parent.append(track);
    };

    const outcome = (parent, result) => {
        const label = document.createElement('span');
        label.style.cssText = `display:inline-block;margin:0.3em 0.8em 0;padding:0.1em 0.5em;line-height:1.3;` +
            `background:${state.colors[result.status]};color:#ffffff`;
        label.textContent = `${result.status} ${result.id}`;
        parent.append(label);
        texts.push({ element: label, name: 'id' });
        line(parent, result.message, 'message');
    };

    const card = ({ outcome: result, tally, checks }) => {
        const element = document.createElement('div');
        element.style.cssText = 'position:absolute;inset:0;display:flex;flex-direction:column;' +
            `justify-content:center;align-items:center;color:${state.colors.text}`;
        const row = (text, background) => {
            const item = document.createElement('div');
            item.style.cssText = 'margin:0.2em;padding:0.2em 0.6em;line-height:1.3';
            if (background) item.style.cssText += `;background:${background};color:#ffffff`;
            item.textContent = text;
            element.append(item);
        };
        row(`Summary: ${result}`, state.colors[result]);
        row(tally);
        checks.forEach((check) => row(`${check.status} ${check.id}`, state.colors[check.status]));
        document.body.replaceChildren(element);
        const cut = element.scrollHeight > element.clientHeight ||
            element.scrollWidth > element.clientWidth;
        return { top: 0, bottom: 0, overflow: cut ? ['card'] : [] };
    };
    if (state.slots.card) return card(state.slots.card);

    const top = bar('top');
    const { title, step } = state.slots;
    if (title) line(top, title.text, 'title');
    if (step) {
        line(top, `Step ${step.number}/${step.total}: ${step.text}`, 'step');
        progress(top, step);
    }
    const bottom = bar('bottom');
    const { note, result } = state.slots;
    if (note) line(bottom, note.text, 'note');
    if (result) outcome(bottom, result);
    document.body.replaceChildren(top, bottom);
    const overflow = texts.filter(overflows).map((text) => text.name);
    return { top: top.offsetHeight, bottom: bottom.offsetHeight, overflow };
}
