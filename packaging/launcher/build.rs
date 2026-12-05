// Embeds app.ico as icon resource 1: the exe's icon in Explorer and the window icon
// (tao's Icon::from_resource(1)).
fn main() {
    println!("cargo:rerun-if-changed=app.rc");
    println!("cargo:rerun-if-changed=app.ico");
    embed_resource::compile("app.rc", embed_resource::NONE)
        .manifest_optional()
        .expect("could not compile app.rc");
}
