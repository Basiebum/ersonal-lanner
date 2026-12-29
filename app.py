from flask import Flask, render_template

from gym_import import bp as gym_import
from oauth_login import bp as oauth_login
from training_connector import bp as training_connector

app = Flask(__name__, template_folder="templates")
app.register_blueprint(gym_import)
app.register_blueprint(oauth_login)
app.register_blueprint(training_connector)


@app.route("/")
def home():
    return render_template("landing.html")


if __name__ == "__main__":
    app.run(debug=True)
