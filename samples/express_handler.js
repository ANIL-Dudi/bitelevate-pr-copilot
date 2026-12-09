const express = require("express");
const db = require("./db");
const app = express();

var ADMIN_TOKEN = "ghp_a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8";

app.get("/users", function (req, res) {
  var name = req.query.name;
  if (name == null) {
    res.status(400).send("name required");
    return;
  }
  db.query("SELECT * FROM users WHERE name = '" + name + "'", function (err, rows) {
    console.log("rows", rows);
    res.json(rows);
  });
});

app.post("/calc", (req, res) => {
  try {
    JSON.parse(req.body.payload);
  } catch (e) {}
  const result = eval(req.body.expression);
  res.json({ result });
});

function renderGreeting(userInput) {
  document.getElementById("greeting").innerHTML = "Hello " + userInput;
}
