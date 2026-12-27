onReady(() => {
  const form = document.querySelector("form#voting-form")
  if (!form) return

  const saveIndicator = document.querySelector("#js-save")
  const saving = saveIndicator.querySelector(".pretalx-vote-badge-primary")
  const saved = saveIndicator.querySelector(".pretalx-vote-badge-success")
  const failed = saveIndicator.querySelector('[role="alert"]')
  const savingSpinner = form.querySelector(".fa-spinner")
  const progress = form.querySelector("#voting-progress")
  let inFlight = false
  let pending = false

  // Each POST sends the whole page. Save in order so an older request
  // cannot overwrite a newer vote or show stale progress.
  form.addEventListener("change", async (event) => {
    if (!event.target.matches('input[type="radio"]')) return
    pending = true
    if (inFlight) return
    inFlight = true
    savingSpinner.classList.remove("d-none")
    saved.classList.add("d-none")
    failed.classList.add("d-none")
    saving.classList.remove("d-none")

    while (pending) {
      pending = false
      try {
        const response = await fetch(form.action, {
          method: "POST",
          body: new FormData(form),
        })
        if (!response.ok) throw new Error()
        const data = await response.json()
        progress.textContent = data.progress
        if (!pending) saved.classList.remove("d-none")
      } catch {
        if (!pending) failed.classList.remove("d-none")
      }
    }
    inFlight = false
    savingSpinner.classList.add("d-none")
    saving.classList.add("d-none")
  })
})
