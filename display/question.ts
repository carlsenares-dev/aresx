// A job's question to the session: its text made safe to draw, its address, and how much of it a row shows.
//
// The text is a model's, which may have read hostile input. It is only ever drawn, as plain text inside a frame of
// its own, and never part of a command.
import type { Row } from './state'

/** Rows of a question the open row draws before it is shortened. */
export const QUESTION_ROWS = 6

/** What only picks the look of the character before it, as in many emoji: left out. */
const VARIATION = /[\u180b-\u180d\u180f\ufe00-\ufe0f\u{e0100}-\u{e01ef}]/gu
/** A character no text here draws as it is: controls, and what changes the text's direction or can't be seen. */
const UNSEEN = /\p{C}|\p{Z}|\p{Default_Ignorable_Code_Point}|\u2800/gu

function visible(char: string): string {
  if (char === ' ' || char === '\n') return char
  if (/\p{Zs}/u.test(char)) return ' '
  const code = char.codePointAt(0)!
  return code < 0x100 ? `\\x${code.toString(16).padStart(2, '0')}` : `\\u${code.toString(16).padStart(4, '0')}`
}

/**
 * A question's text as every place draws it: its own line breaks (at most one empty line in a row), and any other
 * control, invisible or direction-changing character spelled out (`\x1b`, `\u202e`), as the scripts print it.
 */
export function questionText(raw: string): string {
  return raw
    .replace(/\r\n?|[\v\f\u0085\u2028\u2029]/g, '\n')
    .replace(/\t/g, '    ')
    .replace(VARIATION, '')
    .replace(UNSEEN, visible)
    // Line by line: for a pattern of spaces at a line's end, some engines try every space of a long run in the line.
    .split('\n')
    .map(line => line.trimEnd())
    .join('\n')
    .replace(/\n{3,}/g, '\n\n')
    .replace(/^\n+|\n+$/g, '')
}

/** A question's address: its job, run and number. A question of another run is another question. */
export const questionKey = (row: Row, number: number) => `${row.key}@${row.run ?? ''}#${number}`

const FIELD = 'answer-'
/**
 * The key of the field that answers a question, another one after each try that failed; and the question a field with
 * that key answers (null for any other element).
 */
export const answerField = (question: string, tries = 0) => `${FIELD}${question}${tries > 0 ? `~${tries}` : ''}`
export const questionOfField = (key: string | undefined) =>
  key?.startsWith(FIELD) ? key.slice(FIELD.length).replace(/~\d+$/, '') : null
export const isOfRow = (question: string, row: Row) => question.startsWith(`${row.key}@`)
export const numberOf = (question: string) => Number(question.slice(question.lastIndexOf('#') + 1))

/** A question's address in words: "question 2 of fix-login". */
export const questionWords = (question: string) => `question ${numberOf(question)} of ${question.replace(/^job:|@.*$/g, '')}`

/** The text on one line in quotes, at most `longest` characters of it. No quote in it can pass for the closing one. */
export function quoted(text: string, longest: number): string {
  const chars = [...text.replace(/\s+/g, ' ').replace(/["\u201c-\u201f\u2033\u2036\u275d\u275e\u301d-\u301f\uff02]/g, "'").trim()]
  return `"${chars.length > longest ? `${chars.slice(0, longest - 1).join('').trimEnd()}…` : chars.join('')}"`
}

/** The cells a character takes at most: scripts and symbols past U+1100 are counted as wide. */
const cells = (word: string) => [...word].reduce((n, char) => n + (char.codePointAt(0)! >= 0x1100 ? 2 : 1), 0)

/** Whether `text`, wrapped at `columns`, may take more than `rows` rows (rather yes than no). */
export function isLongerThan(text: string, columns: number, rows: number): boolean {
  let used = 0
  for (const line of text.split('\n')) {
    used += 1
    let at = 0
    for (const word of line.split(' ')) {
      const size = cells(word)
      if (at > 0 && at + 1 + size <= columns) {
        at += 1 + size
        continue
      }
      if (at > 0) used += 1
      used += Math.max(0, Math.ceil(size / columns) - 1)
      at = size > columns ? size % columns || columns : Math.max(size, 1)
    }
    if (used > rows) return true
  }
  return false
}
