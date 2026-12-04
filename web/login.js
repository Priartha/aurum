"use strict";

const form = document.querySelector("form");
const changingPassword = new URLSearchParams(location.search).has("password");
const username = document.getElementById("username");
const password = document.getElementById("password");
const newPassword = document.getElementById("newPassword");
const submitButton = document.getElementById("submit");
const error = document.getElementById("error");

if (changingPassword) {
  document.title = "Change password · Aurum";
  document.getElementById("title").textContent = submitButton.textContent = "Change password";
  document.getElementById("userField").hidden = username.disabled = true;
  document.getElementById("newField").hidden = newPassword.disabled = false;
  document.getElementById("passwordLabel").textContent = "Current password";
  document.getElementById("back").hidden = false;
  newPassword.required = true;
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  submitButton.disabled = true;
  error.textContent = "";
  const body = changingPassword
    ? { current_password: password.value, new_password: newPassword.value }
    : { username: username.value.trim(), password: password.value };
  try {
    const response = await fetch(changingPassword ? "/api/password" : "/api/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (response.ok) {
      location.replace("/");
      return;
    }
    const data = await response.json();
    if (changingPassword && data.error === "Sign in required") {
      location.replace("/login");
      return;
    }
    error.textContent = typeof data.detail === "string" ? data.detail : "Check your details and try again.";
  } catch {
    error.textContent = "Could not reach Aurum. Try again.";
  } finally {
    submitButton.disabled = false;
  }
});
