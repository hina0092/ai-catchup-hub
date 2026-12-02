import { test } from 'node:test'
import assert from 'node:assert/strict'
import { followStory, updateVisibleStories } from '../src/followStory.js'

test('reading a story outside the sidebar scrolls only its container into view', () => {
  for (const [top, bottom, expected] of [[640, 704, 116], [-30, 34, -66]]) {
    const calls = []
    const sidebar = {
      clientHeight: 576,
      getBoundingClientRect: () => ({ top: 24, bottom: 600 }),
      querySelector: () => ({ getBoundingClientRect: () => ({ top, bottom }) }),
      scrollBy: value => calls.push(value),
    }
    followStory(sidebar)
    assert.deepEqual(calls, [{ top: expected, behavior: 'instant' }])
  }
})

test('visible entries, hidden mobile sidebar and empty results do not scroll', () => {
  const sidebar = {
    clientHeight: 576,
    getBoundingClientRect: () => ({ top: 24, bottom: 600 }),
    querySelector: () => ({ getBoundingClientRect: () => ({ top: 100, bottom: 164 }) }),
    scrollBy: () => assert.fail('no scrolling needed'),
  }
  followStory(sidebar)
  followStory({ ...sidebar, clientHeight: 0 })
  followStory({ ...sidebar, querySelector: () => null })
  followStory(null)
})

test('partial observer batches retain the first visible compact card when later cards enter or leave', () => {
  const visible = new Set()
  const card = (id, top) => ({ dataset: { storyId: id }, getBoundingClientRect: () => ({ top }) })
  const first = card('first', 100), second = card('second', 350), third = card('third', 600)
  const entry = (target, isIntersecting = true) => ({ target, isIntersecting })
  assert.equal(updateVisibleStories(visible, [entry(first), entry(second)]), 'first')
  assert.equal(updateVisibleStories(visible, [entry(third)]), 'first')
  assert.equal(updateVisibleStories(visible, [entry(first, false)]), 'second')
  assert.equal(updateVisibleStories(visible, [entry(first)]), 'first')
  assert.equal(updateVisibleStories(visible, [entry(third, false)]), 'first')
  visible.clear()
  assert.equal(updateVisibleStories(visible, []), undefined)
})
