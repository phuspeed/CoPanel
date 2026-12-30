// Remove terminal control sequences before displaying the installer log.
export function stripAnsi(text: string): string {
  if (!text) return '';
  return text
    .replace(/(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)/g, '')
    .replace(/(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]/g, '')
    .replace(/(?:\\x1b|\\u001b|\\033|\\e)\[[0-?]*[ -/]*[@-~]/gi, '')
    .replace(/\x1b[()][0-9A-Za-z]/g, '')
    // Some log transports drop the ESC character and leave only the color code.
    .replace(/\[(?:[0-9]{1,3}(?:;[0-9]{1,3})*)?m/g, '')
    .replace(/(?:\x1b(?:\[[0-?]*[ -/]*)?|\x9b[0-?]*)$/, '')
    .replace(/\r\n/g, '\n')
    .replace(/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/g, '');
}
