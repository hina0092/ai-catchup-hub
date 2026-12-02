// Move only the sidebar: scrollIntoView would also move the reading surface.
export function followStory(sidebar) {
  const selected = sidebar?.querySelector('[aria-current="step"]')
  if (!selected || sidebar.clientHeight === 0) return
  const frame = sidebar.getBoundingClientRect()
  const item = selected.getBoundingClientRect()
  const padding = 12
  if (item.top < frame.top + padding) {
    sidebar.scrollBy({ top: item.top - frame.top - padding, behavior: 'instant' })
  } else if (item.bottom > frame.bottom - padding) {
    sidebar.scrollBy({ top: item.bottom - frame.bottom + padding, behavior: 'instant' })
  }
}

export function updateVisibleStories(visible, entries) {
  for (const entry of entries) {
    if (entry.isIntersecting) visible.add(entry.target)
    else visible.delete(entry.target)
  }
  // Observer callbacks contain only changed intersections, not every visible card.
  return [...visible].sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top)[0]?.dataset.storyId
}
