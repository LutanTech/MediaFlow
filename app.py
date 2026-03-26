import os
import subprocess
import uuid
import io
import shutil
import json
from flask import Flask, request, jsonify, send_file
from flask_cors import CORS
from flask_sqlalchemy import SQLAlchemy
from datetime import datetime

app = Flask(__name__)
CORS(app)

app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///media_studio.db"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["JSON_SORT_KEYS"] = False

db = SQLAlchemy(app)

ALLOWED_FORMATS = {"mp3", "wav", "m4a", "mp4"}

class MediaAsset(db.Model):
    id = db.Column(db.String(36), primary_key=True)
    filename = db.Column(db.String(255), nullable=False)
    data = db.Column(db.LargeBinary, nullable=False)
    mimetype = db.Column(db.String(50))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class Project(db.Model):
    id = db.Column(db.String(36), primary_key=True)
    name = db.Column(db.String(255), default="Untitled Project")
    state = db.Column(db.Text, default="[]") 
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

with app.app_context():
    db.create_all()

def run_ffmpeg(args):
    try:
        subprocess.run(["ffmpeg", "-y"] + args, check=True, capture_output=True)
        return True
    except subprocess.CalledProcessError as e:
        print(e.stderr.decode())
        return False

def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_FORMATS

@app.route("/")
def home():
    return jsonify({"status": "Media Studio API running", "version": "2.0"})

@app.route("/projects", methods=["POST"])
def create_project():
    project_id = request.json.get("id") or str(uuid.uuid4())
    project = Project(id=project_id, name=request.json.get("name", "New Project"))
    db.session.add(project)
    db.session.commit()
    return jsonify({"id": project.id, "status": "created"})

@app.route("/projects/<project_id>", methods=["GET"])
def get_project(project_id):
    project = db.session.get(Project, project_id)
    if not project:
        return jsonify({"error": "Project not found"}), 404
    return jsonify({
        "id": project.id,
        "name": project.name,
        "state": json.loads(project.state)
    })

@app.route("/projects/<project_id>/state", methods=["PATCH"])
def update_project_state(project_id):
    project = db.session.get(Project, project_id)
    if not project:
        return jsonify({"error": "Project not found"}), 404
    
    state_data = request.json.get("state")
    if state_data is not None:
        project.state = json.dumps(state_data)
        db.session.commit()
    return jsonify({"status": "updated"})

@app.route("/upload", methods=["POST"])
def upload_file():
    if "file" not in request.files:
        return jsonify({"error": "No file"}), 400
    
    file = request.files["file"]
    if not allowed_file(file.filename):
        return jsonify({"error": "File type not supported"}), 400

    asset_id = str(uuid.uuid4())
    asset = MediaAsset(
        id=asset_id,
        filename=file.filename,
        data=file.read(),
        mimetype=file.mimetype
    )
    db.session.add(asset)
    db.session.commit()
    
    return jsonify({
        "id": asset_id,
        "filename": file.filename
    })

@app.route("/process", methods=["POST"])
def process_media():
    if "file" not in request.files:
        return jsonify({"error": "No file provided"}), 400

    file = request.files["file"]
    if not allowed_file(file.filename):
        return jsonify({"error": "File type not supported"}), 400

    operation = request.form.get("operation", "convert")
    fmt = request.form.get("format", "mp3")
    bitrate = request.form.get("bitrate", "128k")
    channels = "1" if request.form.get("channels") == "mono" else "2"

    work_dir = os.path.join("/tmp", f"work_{uuid.uuid4()}")
    os.makedirs(work_dir, exist_ok=True)

    input_path = os.path.join(work_dir, "input_file")
    output_path = os.path.join(work_dir, f"output.{fmt}")

    try:
        file.save(input_path)
        cmd_args = []
        if operation == "trim":
            start = request.form.get("start")
            end = request.form.get("end")
            if start: cmd_args += ["-ss", start]
            if end: cmd_args += ["-to", end]

        cmd_args += ["-i", input_path, "-ab", bitrate, "-ac", channels, output_path]

        if not run_ffmpeg(cmd_args):
            return jsonify({"error": "Processing failed"}), 500

        with open(output_path, "rb") as f:
            data = f.read()

        asset_id = str(uuid.uuid4())
        asset = MediaAsset(
            id=asset_id,
            filename=f"processed_{file.filename.rsplit('.', 1)[0]}.{fmt}",
            data=data,
            mimetype=f"audio/{fmt}"
        )
        db.session.add(asset)
        db.session.commit()

        return jsonify({"status": "success", "asset_id": asset_id, "filename": asset.filename})
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

@app.route("/join", methods=["POST"])
def join_media():
    clips = request.json.get("clips", [])
    if not clips:
        return jsonify({"error": "No clips provided"}), 400

    work_dir = os.path.join("/tmp", f"join_{uuid.uuid4()}")
    os.makedirs(work_dir, exist_ok=True)

    try:
        inputs = []
        filter_complex = ""
        valid_count = 0

        for i, clip in enumerate(clips):
            asset = db.session.get(MediaAsset, clip["asset_id"])
            if not asset: continue

            raw_path = os.path.join(work_dir, f"raw_{i}.tmp")
            with open(raw_path, "wb") as f:
                f.write(asset.data)

            trimmed_path = os.path.join(work_dir, f"trim_{i}.wav")
            start = clip.get("trim_start", 0)
            end = clip.get("trim_end", clip.get("duration", 10))

            trim_cmd = ["-ss", str(start), "-to", str(end), "-i", raw_path, trimmed_path]
            run_ffmpeg(trim_cmd)

            inputs += ["-i", trimmed_path]
            delay = int(float(clip.get("start_offset_ms", clip.get("startTime", 0) * 1000)))
            filter_complex += f"[{valid_count}:a]adelay={delay}|{delay}[a{valid_count}];"
            valid_count += 1

        if valid_count == 0:
            return jsonify({"error": "No valid assets found"}), 404

        mix = "".join([f"[a{i}]" for i in range(valid_count)])
        filter_complex += f"{mix}amix=inputs={valid_count}:duration=longest[out]"

        output_file = f"master_{uuid.uuid4()}.mp3"
        output_path = os.path.join(work_dir, output_file)
        cmd = inputs + ["-filter_complex", filter_complex, "-map", "[out]", "-ac", "2", output_path]

        if not run_ffmpeg(cmd):
            return jsonify({"error": "Join failed"}), 500

        with open(output_path, "rb") as f:
            data = f.read()

        asset = MediaAsset(
            id=str(uuid.uuid4()),
            filename=output_file,
            data=data,
            mimetype="audio/mp3"
        )
        db.session.add(asset)
        db.session.commit()

        return jsonify({"status": "joined", "asset_id": asset.id})
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

@app.route("/download/<asset_id>")
def download_asset(asset_id):
    asset = db.session.get(MediaAsset, asset_id)
    if not asset:
        return jsonify({"error": "Not found"}), 404
    return send_file(
        io.BytesIO(asset.data),
        mimetype=asset.mimetype,
        as_attachment=True,
        download_name=asset.filename
    )

@app.route("/assets", methods=["GET"])
def list_assets():
    assets = MediaAsset.query.order_by(MediaAsset.created_at.desc()).all()
    return jsonify([
        {
            "id": a.id,
            "filename": a.filename,
            "created_at": a.created_at.isoformat()
        }
        for a in assets
    ])

if __name__ == "__main__":
    app.run(debug=True, port=5000)