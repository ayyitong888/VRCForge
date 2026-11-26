export async function openAppSelect(control) {
  if (await control.getAttribute("aria-expanded") !== "true") await control.click();
  const listId = await control.getAttribute("aria-controls");
  return control.page().locator(`[role=listbox][id=${JSON.stringify(listId)}]`);
}

export function appSelectOption(listbox, value) {
  return listbox.locator(`[role=option][data-value=${JSON.stringify(value)}]`);
}

export async function selectAppOption(control, value) {
  const listbox = await openAppSelect(control);
  await appSelectOption(listbox, value).click();
}
